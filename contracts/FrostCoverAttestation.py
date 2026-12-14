# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

"""FrostCoverAttestation — parametric frost cover, attested on chain.

An insurer creates a policy for one place (latitude/longitude in
integer microdegrees), one covered UTC day, a frost threshold in
tenths of a degree Celsius (-20 = -2.0 C), and a payout in whole GEN.
The payout is locked in the contract at creation. The cover is
parametric: it pays out when the day's minimum temperature at that
place reached the threshold — no claim form, no loss adjuster, no
argument about how cold the night was.

The caller never supplies a data source. Both source URLs are built
by the contract itself from the policy's stored coordinates and
covered date, so nobody can point the attestation at a warmer town,
a different day, or a page they control:

- Open-Meteo archive (ERA5 reanalysis), daily temperature_2m_min.
- NASA POWER, daily T2M_MIN.

Why consensus: the day's minimum is a fact published by both
services, but reanalysis values get revised, the two services use
different grids, and one model call can misread a number. The
insurer wants the warmest defensible reading, the insured the
coldest, so neither side's word can settle it. The leader and each
validator independently fetch the same two contract-built URLs and
transcribe the two raw minimum-temperature tokens exactly as
printed — no arithmetic, no judgement. Deterministic code then
parses each raw token into tenths of a degree (rounding half away
from zero) and takes the agreed reading as the MAXIMUM of the two:
the conservative reading for a payout, because both sources must
have reached the frost threshold before money moves. One source
reporting an unusually cold night cannot trigger a payout on its
own. The round only finalizes when both sides agree exactly on the
two per-source tenths, the agreed tenths, and how many sources
loaded.

A missing value never settles anything. If either source reports
null, omits the day, or returns its fill value (NASA POWER uses
-999), the attestation fails closed and the policy stays ACTIVE
for a later retry.

Settlement is deterministic. An agreed reading at or below the
threshold pays the locked payout to the beneficiary immediately,
whenever the attestation runs. An agreed reading above the
threshold is only an observation while reanalysis data is still
settling: within 7 days after the covered day the reading is
recorded (attempt count, last agreed tenths, attempt time) and the
policy stays ACTIVE so it can be attested again after a revision.
Only from covered day + 7 days does an above-threshold reading
settle the policy as NO_PAYOUT, with the funds still locked.

The insurer can cancel only before the covered day starts, so a
policy cannot be pulled once the frost night is under way or has
already happened. Funds are never locked forever: from covered
day + 30 days anyone can expire an ACTIVE or NO_PAYOUT policy and
the locked payout returns to the insurer.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timezone

from genlayer import *


# Error prefixes. Failures are raised as gl.vm.UserError with one of
# these so the leader and the validators can tell deterministic failures
# apart from transient ones: [EXPECTED] and [EXTERNAL] must match
# exactly, [TRANSIENT] only has to be transient on both sides, and
# [LLM_ERROR] never agrees, so a bad model answer rotates the leader
# instead of locking bad state in.
ERR_EXPECTED = "[EXPECTED]"
ERR_EXTERNAL = "[EXTERNAL]"
ERR_TRANSIENT = "[TRANSIENT]"
ERR_LLM = "[LLM_ERROR]"

ONE_GEN = u256(10**18)

# Largest whole-GEN payout that still fits in u256 atto GEN.
MAX_PAYOUT_GEN = (2**256 - 1) // 10**18

# Bounds on a policy. Latitude/longitude are integer microdegrees:
# latitude -90_000_000..90_000_000, longitude -180_000_000..180_000_000.
MIN_LAT_MICRO = -90000000
MAX_LAT_MICRO = 90000000
MIN_LON_MICRO = -180000000
MAX_LON_MICRO = 180000000
# Frost threshold in tenths of a degree Celsius: -60.0 C..30.0 C.
# Below -60 C no crop cover is priced; above 30 C it is not frost.
MIN_THRESHOLD_TENTHS = -600
MAX_THRESHOLD_TENTHS = 300
# A transcribed daily minimum outside -100.0 C..100.0 C is not a
# temperature reading, it is a misread token.
MIN_READING_TENTHS = -1000
MAX_READING_TENTHS = 1000
# NASA POWER fill value for a missing day, in tenths: -999.0 C.
FILL_TENTHS = -9990

SECONDS_PER_DAY = u256(86400)
# An above-threshold reading settles as NO_PAYOUT only once this long
# has passed since the covered day started: 7 days, while reanalysis
# values are still being revised.
FINALIZE_WAIT_SECONDS = u256(604800)
# From covered day + 30 days an ACTIVE or NO_PAYOUT policy can be
# expired and the locked payout returned to the insurer.
EXPIRE_WAIT_SECONDS = u256(2592000)

# Both bound sources must load: the agreed reading is the maximum of
# the two, so a one-source number can never settle a payout.
SOURCES_REQUIRED = 2

# Bounded extraction (see _extract_relevant): the judge cuts a few
# slices around the temperature key instead of reading the page head,
# and caps the excerpt length, so the prompt stays bounded whatever
# else the response carries.
EXTRACT_MAX_SLICES = 4
EXTRACT_SLICE_LEAD_CHARS = 60
EXTRACT_SLICE_TAIL_CHARS = 260
MAX_EXCERPT_CHARS = 1600

POLICY_ACTIVE = "ACTIVE"
POLICY_PAID = "PAID"
POLICY_NO_PAYOUT = "NO_PAYOUT"
POLICY_CANCELLED = "CANCELLED"
POLICY_EXPIRED = "EXPIRED"

OUTCOME_PAID = "PAID"
OUTCOME_NO_PAYOUT = "NO_PAYOUT"
OUTCOME_OBSERVED = "OBSERVED"


@allow_storage
@dataclass
class Policy:
    """One insured place and day: who pays, who is paid, what is locked."""

    policy_id: u256
    insurer: Address
    beneficiary: Address
    # Integer microdegrees, signed: 52520000 = 52.52 deg.
    lat_micro: i256
    lon_micro: i256
    # Unix seconds at UTC midnight of the covered day.
    covered_date: u256
    # Frost threshold in tenths of a degree Celsius: -20 = -2.0 C.
    threshold_tenths: i256
    # Original payout in atto GEN; never changes after creation.
    payout_amount: u256
    # GEN still locked in this policy: the payout while ACTIVE or
    # NO_PAYOUT, 0 once it has been paid out, refunded, or expired.
    locked: u256
    status: str
    # Latest attestation record, empty / 0 until the first attempt.
    # The raw tokens are stored exactly as transcribed, so a reader
    # can re-derive the tenths and check the rounding.
    open_meteo_raw: str
    nasa_raw: str
    open_meteo_tenths: i256
    nasa_tenths: i256
    last_agreed_tenths: i256
    # 1 once at least one attestation attempt has recorded a reading.
    has_observation: u256
    attempts: u256
    last_attempt_at: u256
    # The two contract-built source URLs, joined with "\n".
    sources: str
    created_at: u256
    # Settlement time (PAID or NO_PAYOUT); 0 while still ACTIVE.
    attested_at: u256
    attested_by: Address


def _fail(prefix: str, detail: str) -> None:
    raise gl.vm.UserError(prefix + " " + detail)


def _now_seconds() -> u256:
    """Current transaction time as unix seconds.

    The GenVM wires the standard library clock to the transaction datetime,
    so every validator observes the same value.
    """
    return u256(int(datetime.now(timezone.utc).timestamp()))


def _as_u256(value, label: str) -> u256:
    """Coerce one numeric argument to u256.

    Studio's write form serializes numbers as JSON strings, and the
    pinned py-genlayer's u256() is a pass-through (typing.NewType), so
    it does not convert them: u256("2000000000000000000") is still the
    string, and the first arithmetic on it crashes with
    TypeError: unsupported operand type(s) for +: 'int' and 'str'. int()
    normalizes both forms (a no-op on values that are already ints). A
    string that is not a whole number raises a clean [EXPECTED] revert
    here instead of letting a bare ValueError escape the contract.
    """
    try:
        return u256(int(value))
    except (TypeError, ValueError):
        raise gl.vm.UserError("[EXPECTED] " + label + " must be a whole number")


def _as_i256(value, label: str) -> i256:
    """Coerce one signed numeric argument to i256.

    Same class of problem as _as_u256, for latitude, longitude, and
    the frost threshold, which are signed. Studio's form delivers
    them as strings ("-20"), and int() normalizes both forms. bool
    is rejected explicitly: it is an int subclass, and True/False
    must never silently become a coordinate or a threshold.
    """
    if isinstance(value, bool):
        raise gl.vm.UserError("[EXPECTED] " + label + " must be a whole number")
    try:
        return i256(int(value))
    except (TypeError, ValueError):
        raise gl.vm.UserError("[EXPECTED] " + label + " must be a whole number")


def _as_address(value, label: str) -> Address:
    """Coerce one address argument to a real Address object.

    Same class of problem as _as_u256: Studio's write form does not
    send an Address-typed argument through the native calldata address
    encoding, so the hex string typed into the form arrives in the
    method as a plain int, not an Address. The zero-address check does
    not catch that (an int never equals an Address), and the first
    storage write of the value then crashes in AddrDesc.set with
    AttributeError: 'int' object has no attribute 'as_bytes'.

    An int is read as the standard big-endian hex-to-int value (the
    same number Python's int("0x...", 16) and JS BigInt produce), so
    int.to_bytes(20, "big") restores the address bytes. Note the SDK's
    Address.as_int is little-endian and is NOT used here: it is an
    internal quirk, while every wire convention (hex strings, the ABI
    codec, EVM uint160) is big-endian.

    A value that is not an address at all (wrong length, negative int,
    int past 2**160, garbage string) fails here as a clean [EXPECTED]
    revert instead of a bare exception escaping the contract. bool is
    rejected explicitly: it is an int subclass, and True/False must
    never silently become addresses 1 and 0.
    """
    if isinstance(value, Address):
        return value
    if isinstance(value, bool):
        raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")
    if isinstance(value, int):
        if value < 0 or value >= (1 << (Address.SIZE * 8)):
            raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")
        return Address(value.to_bytes(Address.SIZE, "big"))
    try:
        return Address(value)
    except Exception:
        raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")


def _max_int(values: list) -> int:
    """Maximum of a non-empty list of ints, in deterministic code."""
    best = values[0]
    for value in values:
        if value > best:
            best = value
    return best


def _error_text(exc) -> str:
    """Read the message out of a UserError / Result, across the runner
    versions that name the payload `.data` or `.message`."""
    for attr in ("data", "message"):
        value = getattr(exc, attr, None)
        if value is not None:
            return str(value)
    return str(exc)


def _leader_error_is_agreeable(leaders_res, judge) -> bool:
    """Decide whether to agree with a leader that failed. Deterministic
    failures (a bad argument, a 4xx) must match exactly. A transient
    failure only has to be transient on both sides. An LLM failure
    always disagrees, so consensus rotates rather than locking bad
    state."""
    leader_msg = _error_text(leaders_res)
    try:
        judge()
    except gl.vm.UserError as exc:
        validator_msg = _error_text(exc)
        if validator_msg.startswith(ERR_EXPECTED) or validator_msg.startswith(ERR_EXTERNAL):
            return validator_msg == leader_msg
        if validator_msg.startswith(ERR_TRANSIENT) and leader_msg.startswith(ERR_TRANSIENT):
            return True
        return False
    except Exception:
        return False
    # The leader failed where this validator succeeded: disagree.
    return False


# --------------------------------------------------------------------------
# Contract-built source URLs. The caller passes no URL anywhere: both
# URLs are pure functions of the stored coordinates and covered date,
# so leader and validator fetch byte-identical addresses and nobody
# can steer the attestation to a different place or day.
# --------------------------------------------------------------------------
def _format_micro(micro) -> str:
    """Integer microdegrees as a signed decimal with 6 places.

    52520000 -> "52.520000", -33680000 -> "-33.680000". Pure integer
    arithmetic: the stored value is already exact to the microdegree,
    so the URL carries exactly the insured coordinates.
    """
    value = int(micro)
    sign = ""
    if value < 0:
        sign = "-"
        value = -value
    whole = value // 1000000
    frac = value % 1000000
    frac_text = str(frac)
    while len(frac_text) < 6:
        frac_text = "0" + frac_text
    return sign + str(whole) + "." + frac_text


def _civil_from_days(days: int) -> tuple:
    """Days since 1970-01-01 -> (year, month, day), proleptic Gregorian.

    Howard Hinnant's civil-from-days algorithm in plain integer
    arithmetic. The covered date is stored as unix seconds, and the
    source URLs need a calendar date; deriving it arithmetically
    keeps the conversion a pure function of the stored value, with
    no clock or timezone involved on either consensus side.
    """
    z = days + 719468
    if z >= 0:
        era = z // 146097
    else:
        era = (z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    year = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    day = doy - (153 * mp + 2) // 5 + 1
    if mp < 10:
        month = mp + 3
    else:
        month = mp - 9
    if month <= 2:
        year = year + 1
    return (year, month, day)


def _pad2(value: int) -> str:
    text = str(value)
    if len(text) < 2:
        text = "0" + text
    return text


def _date_parts(covered_date) -> tuple:
    """Covered date as ("YYYY-MM-DD", "YYYYMMDD") for the two APIs."""
    days = int(covered_date) // 86400
    year, month, day = _civil_from_days(days)
    year_text = str(year)
    while len(year_text) < 4:
        year_text = "0" + year_text
    dashed = year_text + "-" + _pad2(month) + "-" + _pad2(day)
    compact = year_text + _pad2(month) + _pad2(day)
    return (dashed, compact)


def _source_urls(lat_micro, lon_micro, covered_date) -> list:
    """The two bound source URLs for one policy, in fixed order:
    Open-Meteo archive first, NASA POWER second."""
    lat = _format_micro(lat_micro)
    lon = _format_micro(lon_micro)
    dashed, compact = _date_parts(covered_date)
    open_meteo = (
        "https://archive-api.open-meteo.com/v1/archive?latitude=" + lat
        + "&longitude=" + lon
        + "&start_date=" + dashed
        + "&end_date=" + dashed
        + "&daily=temperature_2m_min&timezone=UTC"
    )
    nasa = (
        "https://power.larc.nasa.gov/api/temporal/daily/point?parameters=T2M_MIN"
        + "&community=AG&longitude=" + lon
        + "&latitude=" + lat
        + "&start=" + compact
        + "&end=" + compact
        + "&format=JSON"
    )
    return [open_meteo, nasa]


def _parse_raw_tenths(raw):
    """Parse one transcribed temperature token into tenths of a degree.

    The model only copies the token exactly as printed ("-4.3",
    "-2.64"); all arithmetic happens here, in deterministic code.
    Rounding is to the nearest tenth, halves away from zero:
    "-2.64" -> -26, "-2.65" -> -27, "2.65" -> 27, "-4.3" -> -43.
    A token that is not a plain signed decimal (digits with an
    optional fractional part) returns None; the caller decides
    whether that is a missing value or a bad transcription.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) == 0:
        return None
    sign = 1
    if text[0] == "-":
        sign = -1
        text = text[1:]
    elif text[0] == "+":
        text = text[1:]
    if len(text) == 0:
        return None
    dot = text.find(".")
    if dot == -1:
        whole_text = text
        frac_text = ""
    else:
        whole_text = text[:dot]
        frac_text = text[dot + 1:]
        if len(frac_text) == 0:
            return None
    if len(whole_text) == 0:
        return None
    for ch in whole_text:
        if ch < "0" or ch > "9":
            return None
    for ch in frac_text:
        if ch < "0" or ch > "9":
            return None
    magnitude = int(whole_text) * 10
    if len(frac_text) >= 1:
        magnitude = magnitude + int(frac_text[0])
    # The remainder past the first fractional digit is at least half
    # a tenth exactly when the second digit is 5 or more (a remainder
    # below half a tenth always starts with 0..4). Half rounds away
    # from zero, so the magnitude grows by one tenth.
    if len(frac_text) >= 2 and frac_text[1] >= "5":
        magnitude = magnitude + 1
    return sign * magnitude


def _is_missing_token(raw) -> bool:
    """True when the transcribed token says the source has no value
    for the covered day: JSON null, or the day simply absent."""
    if not isinstance(raw, str):
        return False
    text = raw.strip().lower()
    return text in ("null", "none", "missing", "")


def _extract_relevant(text: str, anchor: str) -> str:
    """Cut bounded slices out of one source response, around its
    temperature key ("temperature_2m_min" for Open-Meteo, "T2M_MIN"
    for NASA POWER).

    Both responses are small, but each carries metadata, units, and
    coordinates around the one number that matters; slices around
    the key keep the value and its date in view and keep the prompt
    bounded whatever else the response grows. The extraction is a
    pure function of the page text, so leader and validator cut the
    identical excerpt. When the anchor is absent the response is not
    the document the contract asked for, and "" tells the caller to
    fail closed instead of letting the model guess.
    """
    positions = []
    start = 0
    while len(positions) < EXTRACT_MAX_SLICES:
        pos = text.find(anchor, start)
        if pos == -1:
            break
        positions.append(pos)
        start = pos + len(anchor)
    if len(positions) == 0:
        return ""
    slices = []
    for pos in positions:
        begin = pos - EXTRACT_SLICE_LEAD_CHARS
        if begin < 0:
            begin = 0
        end = pos + EXTRACT_SLICE_TAIL_CHARS
        slices.append(text[begin:end])
    return "\n---\n".join(slices)[:MAX_EXCERPT_CHARS]


def _validate_transcription(answer) -> tuple:
    """Check the model's transcription; return (open_meteo_raw, nasa_raw).

    The answer must be a JSON object with exactly the two raw tokens
    as strings, copied from the excerpts. The model is never asked
    for tenths, an agreed value, or a payout decision — those are
    derived by deterministic code — so anything else in the answer
    is ignored, and a missing or non-string token is an [LLM_ERROR]:
    a model that cannot copy two numbers in the required shape is
    not a model whose numbers can settle a payout.
    """
    if not isinstance(answer, dict):
        _fail(ERR_LLM, "model answer was not a JSON object")
    open_meteo_raw = answer.get("open_meteo_raw")
    nasa_raw = answer.get("nasa_raw")
    if not isinstance(open_meteo_raw, str) or not isinstance(nasa_raw, str):
        _fail(ERR_LLM, "model answer must carry open_meteo_raw and nasa_raw as strings")
    return (open_meteo_raw.strip(), nasa_raw.strip())


def _reading_tenths(raw: str, source_name: str) -> int:
    """Turn one transcribed token into tenths, failing closed.

    A null / missing token or the NASA fill value (-999) means the
    source has no reading for the covered day yet: [TRANSIENT], the
    policy stays ACTIVE, and a later retry can succeed once the
    data lands. A token that does not parse, or parses to something
    no thermometer reports, is a bad transcription: [LLM_ERROR].
    """
    if _is_missing_token(raw):
        _fail(ERR_TRANSIENT, source_name + " has no minimum temperature for the covered day yet")
    tenths = _parse_raw_tenths(raw)
    if tenths is None:
        _fail(ERR_LLM, source_name + " token is not a plain decimal number")
    if tenths == FILL_TENTHS:
        _fail(ERR_TRANSIENT, source_name + " reports its fill value for the covered day")
    if tenths < MIN_READING_TENTHS or tenths > MAX_READING_TENTHS:
        _fail(ERR_LLM, source_name + " token is outside the plausible temperature range")
    return tenths


def _verify_frost_result(result: dict, requested_sources: list) -> bool:
    """Verify a complete frost result before anyone trusts it.

    The result a consensus round stores must stand on its own: the
    sources are exactly the two contract-built URLs, both loaded,
    each raw token parses (rounding half away from zero) to exactly
    the tenths claimed for it, neither token is a missing/fill
    value, and the agreed tenths are exactly the maximum of the two
    per-source tenths. A leader whose tenths its own raw tokens do
    not support is not agreed with — the stored record must check
    out, not rest on the leader's word.
    """
    if not isinstance(result, dict):
        return False
    if result.get("sources") != requested_sources:
        return False
    loaded = result.get("sources_loaded")
    if not isinstance(loaded, int) or isinstance(loaded, bool):
        return False
    if loaded != SOURCES_REQUIRED:
        return False
    open_meteo_raw = result.get("open_meteo_raw")
    nasa_raw = result.get("nasa_raw")
    open_meteo_tenths = result.get("open_meteo_tenths")
    nasa_tenths = result.get("nasa_tenths")
    agreed_tenths = result.get("agreed_tenths")
    for tenths in (open_meteo_tenths, nasa_tenths, agreed_tenths):
        if not isinstance(tenths, int) or isinstance(tenths, bool):
            return False
    if _is_missing_token(open_meteo_raw) or _is_missing_token(nasa_raw):
        return False
    if _parse_raw_tenths(open_meteo_raw) != open_meteo_tenths:
        return False
    if _parse_raw_tenths(nasa_raw) != nasa_tenths:
        return False
    for tenths in (open_meteo_tenths, nasa_tenths):
        if tenths == FILL_TENTHS:
            return False
        if tenths < MIN_READING_TENTHS or tenths > MAX_READING_TENTHS:
            return False
    if agreed_tenths != _max_int([open_meteo_tenths, nasa_tenths]):
        return False
    return True


def _build_frost_prompt(lat_micro, lon_micro, covered_date, excerpts: list) -> str:
    """Build the exact prompt both consensus sides run.

    The prompt is a pure function of the policy's own fields and the
    fetched excerpts, so leader and validator judge the same
    question. It asks for transcription only — the two raw minimum
    temperature tokens, copied character for character. It never
    mentions the threshold and never asks for tenths, an agreed
    value, or a payout decision, because the contract derives all
    of those itself.
    """
    dashed, compact = _date_parts(covered_date)
    prompt = (
        "You are transcribing daily minimum temperatures from two "
        "weather data excerpts for a parametric frost policy. "
        "Answer with JSON only, using exactly two keys:\n"
        '- "open_meteo_raw": the raw temperature_2m_min value for '
        + dashed
        + " in the Open-Meteo excerpt, copied exactly as printed\n"
        '- "nasa_raw": the raw T2M_MIN value for '
        + compact
        + " in the NASA POWER excerpt, copied exactly as printed\n\n"
        "Rules:\n"
        "- Copy each number token character for character, including "
        "its sign and decimal places, as a JSON string. For example, "
        'a printed value of -4.3 is reported as "-4.3" and -2.64 as '
        '"-2.64".\n'
        "- Do not convert units, do not round, do not calculate, and "
        "do not judge whether it was cold enough for anything.\n"
        "- In the Open-Meteo excerpt the value is the number in the "
        "daily temperature_2m_min list, not the unit string. In the "
        "NASA POWER excerpt the value is the number stored under "
        "the date key inside T2M_MIN, not the unit or longname.\n"
        '- If a value is null or the day is absent from an excerpt, '
        'report that token as "null". If NASA POWER prints its fill '
        "value -999, copy it exactly as printed.\n"
        "- Read the values from the excerpts themselves. Do not use "
        "outside knowledge and do not guess a value for another "
        "place or day."
    )
    prompt += "\n\nInsured location: latitude " + _format_micro(lat_micro)
    prompt += ", longitude " + _format_micro(lon_micro)
    prompt += "\nCovered day (UTC): " + dashed
    prompt += "\n\nSources:\n" + json.dumps(excerpts)
    return prompt


# --------------------------------------------------------------------------
# Consensus worker (module level: it takes plain values, touches no
# storage, and is shared by leader and validators, so both sides run
# the same code).
# --------------------------------------------------------------------------
def _judge(lat_micro, lon_micro, covered_date) -> dict:
    """Fetch the two bound sources, transcribe both raw tokens, and
    return the judgement: each source's tenths and the agreed tenths
    (the maximum of the two), all derived by deterministic code from
    the transcribed tokens. Raises a prefixed gl.vm.UserError on
    failure, and never returns a one-source reading."""
    urls = _source_urls(lat_micro, lon_micro, covered_date)
    anchors = ["temperature_2m_min", "T2M_MIN"]
    names = ["Open-Meteo", "NASA POWER"]
    excerpts = []
    for index in range(len(urls)):
        url = urls[index]
        try:
            resp = gl.nondet.web.get(url)
        except Exception:
            _fail(ERR_TRANSIENT, names[index] + " is temporarily unavailable")
        status = resp.status
        # Any 2xx counts as loaded: a feed that returns 202 with a
        # full body is readable evidence.
        if 200 <= status < 300:
            raw = resp.body
            if raw is None:
                text = ""
            elif isinstance(raw, bytes):
                text = raw.decode("utf-8", "ignore")
            else:
                text = str(raw)
            if len(text) == 0:
                _fail(ERR_TRANSIENT, names[index] + " returned an empty response")
            excerpt = _extract_relevant(text, anchors[index])
            if excerpt == "":
                _fail(ERR_EXTERNAL, names[index] + " response has no " + anchors[index] + " value")
            excerpts.append({"source": url, "text": excerpt})
        elif status == 429 or status >= 500:
            _fail(ERR_TRANSIENT, names[index] + " is temporarily unavailable")
        else:
            _fail(ERR_EXTERNAL, names[index] + " request failed with status " + str(status))
    prompt = _build_frost_prompt(lat_micro, lon_micro, covered_date, excerpts)
    try:
        answer = gl.nondet.exec_prompt(prompt, response_format="json")
    except Exception:
        raise gl.vm.UserError("[LLM_ERROR] frost model call failed")
    open_meteo_raw, nasa_raw = _validate_transcription(answer)
    open_meteo_tenths = _reading_tenths(open_meteo_raw, "Open-Meteo")
    nasa_tenths = _reading_tenths(nasa_raw, "NASA POWER")
    agreed_tenths = _max_int([open_meteo_tenths, nasa_tenths])
    return {
        "sources": urls,
        "sources_loaded": u256(SOURCES_REQUIRED),
        "open_meteo_raw": open_meteo_raw,
        "nasa_raw": nasa_raw,
        "open_meteo_tenths": open_meteo_tenths,
        "nasa_tenths": nasa_tenths,
        "agreed_tenths": agreed_tenths,
    }


def _policy_to_dict(policy: Policy) -> dict:
    return {
        "policy_id": policy.policy_id,
        "insurer": policy.insurer.as_hex,
        "beneficiary": policy.beneficiary.as_hex,
        "lat_micro": policy.lat_micro,
        "lon_micro": policy.lon_micro,
        "covered_date": policy.covered_date,
        "threshold_tenths": policy.threshold_tenths,
        "payout_amount": policy.payout_amount,
        "locked": policy.locked,
        "status": policy.status,
        "open_meteo_raw": policy.open_meteo_raw,
        "nasa_raw": policy.nasa_raw,
        "open_meteo_tenths": policy.open_meteo_tenths,
        "nasa_tenths": policy.nasa_tenths,
        "last_agreed_tenths": policy.last_agreed_tenths,
        "has_observation": policy.has_observation,
        "attempts": policy.attempts,
        "last_attempt_at": policy.last_attempt_at,
        "sources": policy.sources.split("\n") if policy.sources != "" else [],
        "created_at": policy.created_at,
        "attested_at": policy.attested_at,
        "attested_by": policy.attested_by.as_hex,
        "found": True,
    }


class FrostCoverAttestation(gl.Contract):
    """Registry of parametric frost policies and their consensus
    attestations.

    A policy pays at most once. While reanalysis data is still
    settling, an above-threshold attestation only records an
    observation and the policy stays ACTIVE for a retry; from
    covered day + 7 days an above-threshold reading settles it as
    NO_PAYOUT. The attestation record is stored in the policy
    itself and stays readable as history.
    """

    policy_counter: u256
    policy_ids: DynArray[u256]
    policies: TreeMap[u256, Policy]

    def __init__(self):
        self.policy_counter = u256(0)

    def _require_policy(self, policy_id: u256) -> Policy:
        if policy_id not in self.policies:
            raise gl.vm.UserError("[EXPECTED] policy does not exist")
        return self.policies[policy_id]

    # -- consensus ------------------------------------------------------
    # One round with gl.vm.run_nondet_unsafe. The leader and each
    # validator re-run _judge against the same two contract-built
    # URLs and must agree exactly on the two per-source tenths, the
    # agreed tenths, and how many sources loaded. The tenths and the
    # agreed maximum are derived by deterministic code from the
    # transcribed raw tokens on both sides, never copied from model
    # output, and no byte-equality check is used on any LLM output
    # anywhere in this contract. The validator also verifies the
    # leader's complete result before agreeing: the bound sources,
    # raw tokens that parse to exactly the claimed tenths, and an
    # agreed value that is exactly the maximum of the two. The same
    # check runs once more in request_attestation before the result
    # is stored, so the stored record is verified as a whole.
    def _attest_with_consensus(self, lat_micro, lon_micro, covered_date) -> dict:
        def leader_fn() -> dict:
            return _judge(lat_micro, lon_micro, covered_date)

        def validator_fn(leaders_res) -> bool:
            if not isinstance(leaders_res, gl.vm.Return):
                return _leader_error_is_agreeable(
                    leaders_res,
                    lambda: _judge(lat_micro, lon_micro, covered_date),
                )
            try:
                mine = _judge(lat_micro, lon_micro, covered_date)
            except Exception:
                return False
            leader = leaders_res.calldata
            if not isinstance(leader, dict):
                return False
            # The stored result must stand on its own: the bound
            # sources, raw tokens that parse to exactly the claimed
            # tenths, and an agreed value that is exactly the
            # maximum of the two per-source tenths.
            if not _verify_frost_result(leader, _source_urls(lat_micro, lon_micro, covered_date)):
                return False
            # Agreement is exact on the four fields that decide the
            # outcome: both per-source tenths, the agreed tenths,
            # and how many sources loaded. The raw tokens themselves
            # may differ in formatting ("-4.30" vs "-4.3") as long as
            # they parse to the same tenths.
            if mine["open_meteo_tenths"] != leader.get("open_meteo_tenths"):
                return False
            if mine["nasa_tenths"] != leader.get("nasa_tenths"):
                return False
            if mine["agreed_tenths"] != leader.get("agreed_tenths"):
                return False
            if mine["sources_loaded"] != leader.get("sources_loaded"):
                return False
            return True

        return gl.vm.run_nondet_unsafe(leader_fn, validator_fn)

    # -- public writes --------------------------------------------------
    @gl.public.write.payable
    def create_policy(
        self,
        lat_micro: i256,
        lon_micro: i256,
        covered_date: u256,
        threshold_tenths: i256,
        payout_gen: u256,
        beneficiary: Address,
    ) -> dict:
        """Create a frost policy for one place and one UTC day and
        lock its payout in the contract.

        The caller is the insurer. Latitude and longitude are signed
        integer microdegrees (52520000 = 52.52 deg, -33680000 =
        -33.68 deg). The covered date is unix seconds at UTC
        midnight. The threshold is in tenths of a degree Celsius
        (-20 = -2.0 C): the policy pays when the agreed daily
        minimum is at or below it. The payout is in whole GEN and
        the attached value must equal it exactly, so the contract
        never holds unaccounted dust. Returns the new policy id."""
        # Coerce numeric arguments up front, before any arithmetic,
        # comparison, or storage (see _as_u256 / _as_i256): Studio's
        # write form can deliver them as strings.
        lat_micro = _as_i256(lat_micro, "latitude")
        lon_micro = _as_i256(lon_micro, "longitude")
        covered_date = _as_u256(covered_date, "covered date")
        threshold_tenths = _as_i256(threshold_tenths, "frost threshold")
        payout_gen = _as_u256(payout_gen, "payout")
        # The beneficiary arrives from Studio's form as a plain int,
        # not an Address (see _as_address); normalize before the zero
        # check, or the check silently passes and the Policy record
        # write crashes.
        beneficiary = _as_address(beneficiary, "beneficiary")
        if beneficiary == Address(bytes(20)):
            raise gl.vm.UserError("[EXPECTED] beneficiary must not be the zero address")
        if lat_micro < MIN_LAT_MICRO or lat_micro > MAX_LAT_MICRO:
            raise gl.vm.UserError("[EXPECTED] latitude must be between -90000000 and 90000000 microdegrees")
        if lon_micro < MIN_LON_MICRO or lon_micro > MAX_LON_MICRO:
            raise gl.vm.UserError("[EXPECTED] longitude must be between -180000000 and 180000000 microdegrees")
        if covered_date % SECONDS_PER_DAY != u256(0):
            raise gl.vm.UserError("[EXPECTED] covered date must be UTC midnight")
        if threshold_tenths < MIN_THRESHOLD_TENTHS or threshold_tenths > MAX_THRESHOLD_TENTHS:
            raise gl.vm.UserError("[EXPECTED] frost threshold must be between -600 and 300 tenths")
        if payout_gen == u256(0):
            raise gl.vm.UserError("[EXPECTED] payout must be greater than zero")
        if payout_gen > MAX_PAYOUT_GEN:
            raise gl.vm.UserError("[EXPECTED] payout is too large")
        payout_amount = payout_gen * ONE_GEN
        if payout_amount != gl.message.value:
            raise gl.vm.UserError("[EXPECTED] locked value must equal the payout amount")
        self.policy_counter = self.policy_counter + u256(1)
        policy_id = self.policy_counter
        self.policies[policy_id] = Policy(
            policy_id=policy_id,
            insurer=gl.message.sender_address,
            beneficiary=beneficiary,
            lat_micro=lat_micro,
            lon_micro=lon_micro,
            covered_date=covered_date,
            threshold_tenths=threshold_tenths,
            payout_amount=payout_amount,
            locked=payout_amount,
            status=POLICY_ACTIVE,
            open_meteo_raw="",
            nasa_raw="",
            open_meteo_tenths=i256(0),
            nasa_tenths=i256(0),
            last_agreed_tenths=i256(0),
            has_observation=u256(0),
            attempts=u256(0),
            last_attempt_at=u256(0),
            sources="",
            created_at=_now_seconds(),
            attested_at=u256(0),
            attested_by=Address(bytes(20)),
        )
        self.policy_ids.append(policy_id)
        return {
            "policy_id": policy_id,
            "status": POLICY_ACTIVE,
            "payout_amount": payout_amount,
            "locked": payout_amount,
            "found": True,
        }

    @gl.public.write
    def request_attestation(self, policy_id: u256) -> dict:
        """Run validator consensus on one policy and settle or record it.

        Anyone may call this: the caller decides nothing, consensus
        does, and the caller supplies no URL — both source URLs are
        built by the contract from the policy's stored coordinates
        and covered date (Open-Meteo archive and NASA POWER). The
        policy must be ACTIVE and the covered day must have ended.
        The leader and each validator fetch both sources and
        transcribe the two raw minimum-temperature tokens; the round
        only finalizes when both sides agree exactly on the two
        per-source tenths, the agreed tenths (the maximum of the
        two, derived by deterministic code), and how many sources
        loaded. A missing or fill value in either source fails the
        round closed and the policy stays ACTIVE.

        Settlement is deterministic: an agreed reading at or below
        the threshold pays the locked payout to the beneficiary at
        once. An agreed reading above the threshold records an
        observation and leaves the policy ACTIVE while reanalysis
        data settles (before covered day + 7 days), so it can be
        retried after a revision; from covered day + 7 days it
        settles the policy as NO_PAYOUT with the funds still locked.
        """
        policy_id = _as_u256(policy_id, "policy id")
        policy = self._require_policy(policy_id)
        if policy.status != POLICY_ACTIVE:
            raise gl.vm.UserError("[EXPECTED] policy is not active")
        now = _now_seconds()
        if now < policy.covered_date + SECONDS_PER_DAY:
            raise gl.vm.UserError("[EXPECTED] covered day has not ended yet")
        # Storage cannot be read inside a nondet block: copy first,
        # then hand the consensus round plain in-memory values.
        policy_mem = gl.storage.copy_to_memory(policy)
        lat_micro = policy_mem.lat_micro
        lon_micro = policy_mem.lon_micro
        covered_date = policy_mem.covered_date
        threshold_tenths = policy_mem.threshold_tenths
        result = self._attest_with_consensus(lat_micro, lon_micro, covered_date)
        # The record that gets stored must verify as a whole, even
        # though consensus already checked it: the bound sources,
        # raw tokens that parse to exactly the claimed tenths, and
        # an agreed value that is exactly their maximum.
        if not _verify_frost_result(result, _source_urls(lat_micro, lon_micro, covered_date)):
            _fail(ERR_EXPECTED, "consensus result failed attestation verification")
        agreed_tenths = int(result["agreed_tenths"])
        policy.open_meteo_raw = result["open_meteo_raw"]
        policy.nasa_raw = result["nasa_raw"]
        policy.open_meteo_tenths = i256(int(result["open_meteo_tenths"]))
        policy.nasa_tenths = i256(int(result["nasa_tenths"]))
        policy.last_agreed_tenths = i256(agreed_tenths)
        policy.has_observation = u256(1)
        policy.attempts = policy.attempts + u256(1)
        policy.last_attempt_at = now
        policy.sources = "\n".join(result["sources"])
        policy.attested_by = gl.message.sender_address
        if agreed_tenths <= int(threshold_tenths):
            outcome = OUTCOME_PAID
            policy.status = POLICY_PAID
            policy.locked = u256(0)
            policy.attested_at = now
        elif now >= covered_date + FINALIZE_WAIT_SECONDS:
            outcome = OUTCOME_NO_PAYOUT
            policy.status = POLICY_NO_PAYOUT
            policy.attested_at = now
        else:
            # Reanalysis values are still being revised: record the
            # observation and stay ACTIVE for a later retry.
            outcome = OUTCOME_OBSERVED
        self.policies[policy_id] = policy
        if outcome == OUTCOME_PAID:
            gl.get_contract_at(policy_mem.beneficiary).emit_transfer(value=policy_mem.payout_amount)
        return {
            "policy_id": policy_id,
            "status": policy.status,
            "outcome": outcome,
            "open_meteo_tenths": i256(int(result["open_meteo_tenths"])),
            "nasa_tenths": i256(int(result["nasa_tenths"])),
            "agreed_tenths": i256(agreed_tenths),
            "sources_loaded": u256(int(result["sources_loaded"])),
            "attempts": policy.attempts,
        }

    @gl.public.write
    def cancel_policy(self, policy_id: u256) -> dict:
        """Cancel an active policy before its covered day and refund
        the locked payout.

        Only the insurer may call this, only while the policy is
        ACTIVE, and only before the covered day starts. Once the
        frost night is under way the insurer cannot pull the cover
        back — that is exactly when the outcome starts to be known.
        The locked payout goes back to the insurer in one transfer.
        """
        policy_id = _as_u256(policy_id, "policy id")
        policy = self._require_policy(policy_id)
        if gl.message.sender_address != policy.insurer:
            raise gl.vm.UserError("[EXPECTED] only the insurer can cancel a policy")
        if policy.status != POLICY_ACTIVE:
            raise gl.vm.UserError("[EXPECTED] policy is not active")
        if _now_seconds() >= policy.covered_date:
            raise gl.vm.UserError("[EXPECTED] policy cannot be cancelled once the covered day has started")
        refund = policy.locked
        policy.locked = u256(0)
        policy.status = POLICY_CANCELLED
        self.policies[policy_id] = policy
        if refund > u256(0):
            gl.get_contract_at(policy.insurer).emit_transfer(value=refund)
        return {"policy_id": policy_id, "status": POLICY_CANCELLED, "refunded": refund}

    @gl.public.write
    def expire_policy(self, policy_id: u256) -> dict:
        """Expire an unattested or NO_PAYOUT policy and refund the
        locked payout.

        Anyone may call this, from covered day + 30 days, while the
        policy is ACTIVE or NO_PAYOUT. The locked payout goes back
        to the insurer in one transfer. A PAID policy cannot expire:
        its payout is already gone.
        """
        policy_id = _as_u256(policy_id, "policy id")
        policy = self._require_policy(policy_id)
        if policy.status != POLICY_ACTIVE and policy.status != POLICY_NO_PAYOUT:
            raise gl.vm.UserError("[EXPECTED] policy cannot expire in its current status")
        if _now_seconds() < policy.covered_date + EXPIRE_WAIT_SECONDS:
            raise gl.vm.UserError("[EXPECTED] policy cannot expire yet")
        refund = policy.locked
        policy.locked = u256(0)
        policy.status = POLICY_EXPIRED
        self.policies[policy_id] = policy
        if refund > u256(0):
            gl.get_contract_at(policy.insurer).emit_transfer(value=refund)
        return {"policy_id": policy_id, "status": POLICY_EXPIRED, "refunded": refund}

    # -- public views ---------------------------------------------------
    @gl.public.view
    def get_policy(self, policy_id: u256) -> dict:
        policy_id = _as_u256(policy_id, "policy id")
        return _policy_to_dict(self._require_policy(policy_id))

    @gl.public.view
    def list_policies(self) -> dict:
        return {"policies": [_policy_to_dict(self.policies[pid]) for pid in self.policy_ids]}

    @gl.public.view
    def stats(self) -> dict:
        active = u256(0)
        paid = u256(0)
        no_payout = u256(0)
        cancelled = u256(0)
        expired = u256(0)
        total_paid = u256(0)
        for pid in self.policy_ids:
            policy = self.policies[pid]
            if policy.status == POLICY_ACTIVE:
                active = active + u256(1)
            if policy.status == POLICY_PAID:
                paid = paid + u256(1)
                total_paid = total_paid + policy.payout_amount
            if policy.status == POLICY_NO_PAYOUT:
                no_payout = no_payout + u256(1)
            if policy.status == POLICY_CANCELLED:
                cancelled = cancelled + u256(1)
            if policy.status == POLICY_EXPIRED:
                expired = expired + u256(1)
        return {
            "policies": u256(len(self.policy_ids)),
            "active": active,
            "paid": paid,
            "no_payout": no_payout,
            "cancelled": cancelled,
            "expired": expired,
            "total_paid": total_paid,
        }
