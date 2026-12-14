# FrostCoverAttestation

Parametric frost cover, attested on chain by validator consensus.

An insurer creates a policy for one place (latitude/longitude in
integer microdegrees), one covered UTC day, a frost threshold in
tenths of a degree Celsius (-20 = -2.0 °C), and a payout in whole
GEN. The payout is locked in the contract at creation. After the
covered day ends, anyone can request an attestation: the contract
fetches the day's minimum temperature from two public weather
services, consensus agrees on the reading, and the contract settles
deterministically — at or below the threshold the beneficiary (the
insured) is paid, above it the policy is eventually NO_PAYOUT and
the funds stay locked until they can be expired.

## Sources are bound by the contract

The caller never supplies a data source. Both source URLs are built
by the contract itself from the policy's stored coordinates and
covered date, so nobody can point the attestation at a warmer town,
a different day, or a page they control:

- Open-Meteo archive (ERA5 reanalysis), `daily=temperature_2m_min`:
  `https://archive-api.open-meteo.com/v1/archive?latitude=<lat>&longitude=<lon>&start_date=<YYYY-MM-DD>&end_date=<same day>&daily=temperature_2m_min&timezone=UTC`
- NASA POWER, `parameters=T2M_MIN`:
  `https://power.larc.nasa.gov/api/temporal/daily/point?parameters=T2M_MIN&community=AG&longitude=<lon>&latitude=<lat>&start=<YYYYMMDD>&end=<same day>&format=JSON`

Coordinates are formatted from the stored integer microdegrees with
six decimal places, and the calendar date is derived from the
stored unix timestamp with a deterministic civil-date conversion.
The two URLs used are stored in the policy's attestation record, so
anyone can re-fetch exactly what the payout was based on.

## Why consensus

The day's minimum is a fact published by both services, but
reanalysis values get revised after the fact, the two services use
different grids, and one model call can misread a number. The
insurer wants the warmest defensible reading, the insured the
coldest, so neither side's word can settle it. The leader and each
validator independently fetch the same two contract-built URLs and
transcribe the two raw minimum-temperature tokens exactly as
printed — no arithmetic, no judgement, and the prompt never
mentions the threshold. Deterministic code parses each raw token
into tenths of a degree (rounding half away from zero: `-2.64` →
-26, `-2.65` → -27, `2.65` → 27) and takes the agreed reading as
the **maximum of the two sources**. That is the conservative
reading for a payout: both sources must have reached the frost
threshold before money moves, so one source reporting an unusually
cold night cannot trigger a payout on its own. The round only
finalizes when both sides agree exactly on the two per-source
tenths, the agreed tenths, and how many sources loaded, and the
validator additionally checks that the leader's tenths are exactly
what its own raw tokens parse to.

A missing value never settles anything. If either source reports
null, omits the day, or returns its fill value (NASA POWER uses
-999), the attestation fails closed and the policy stays ACTIVE
for a later retry. Both sources must load; a one-source reading
can never settle a payout.

## State machine

Per policy:

```
ACTIVE -> PAID (agreed reading at or below threshold, any time)
ACTIVE -> ACTIVE (above threshold before covered day + 7 days:
                  observation recorded, retry after data revision)
ACTIVE -> NO_PAYOUT (above threshold from covered day + 7 days)
ACTIVE -> CANCELLED (insurer only, before the covered day starts)
ACTIVE / NO_PAYOUT -> EXPIRED (anyone, from covered day + 30 days)
```

Reanalysis data is revised for days after the fact, so an
above-threshold reading does not settle the policy immediately:
within 7 days after the covered day it is recorded (attempt count,
last agreed tenths, attempt time, both raw tokens) and the policy
stays ACTIVE. A payout has no such wait — reaching the threshold
pays at once, whenever the attestation runs.

The insurer can cancel only before the covered day starts. Once
the frost night is under way, the outcome starts to be known, and
the cover cannot be pulled back.

## Money rules

Amounts are atto GEN (1 GEN = 10^18). `create_policy` is payable
and the attached value must equal the payout exactly, so the
contract never holds unaccounted dust. The payout is given in
whole GEN (`payout_gen`) and converted to atto GEN inside the
contract. Each policy keeps its original `payout_amount` forever
and a `locked` amount that starts at the payout and drops to 0
when the money moves.

- PAID: the locked payout goes to the beneficiary in one transfer.
- NO_PAYOUT: the locked payout stays in the policy.
- `cancel_policy`: the locked payout goes back to the insurer.
- `expire_policy`: the locked payout goes back to the insurer.
- A PAID policy cannot expire: its payout is already gone.

## Methods

Writes (4):

- `create_policy(lat_micro, lon_micro, covered_date,
  threshold_tenths, payout_gen, beneficiary)` — payable.
  Latitude/longitude are signed integer microdegrees (52520000 =
  52.52°, -33680000 = -33.68°). The covered date is unix seconds
  at UTC midnight. The threshold is -600..300 tenths (-60.0 °C to
  30.0 °C). The attached value must equal the payout exactly.
- `request_attestation(policy_id)` — run consensus and settle or
  record an observation. No URL argument: the contract builds both
  source URLs from the stored policy. Only after the covered day
  has ended, only while ACTIVE.
- `cancel_policy(policy_id)` — insurer only, while ACTIVE, and
  only before the covered day starts. Refunds the locked payout.
- `expire_policy(policy_id)` — anyone, from covered day + 30 days,
  while ACTIVE or NO_PAYOUT. Refunds the locked payout.

Views (3):

- `get_policy(policy_id)` — one policy with its attestation
  record: raw tokens, per-source tenths, last agreed tenths,
  attempts, and the two source URLs.
- `list_policies()` — all policies, in creation order.
- `stats()` — `policies`, `active`, `paid`, `no_payout`,
  `cancelled`, `expired`, `total_paid` (atto GEN).

## Tests

Direct-mode tests live in `tests/direct/`. They run the contract
in-process with mocked source responses and mocked model
transcriptions. The web mocks are registered for the exact URLs
the contract is expected to build, so the tests also pin down the
URL construction (signed microdegree formatting, civil-date
conversion, leap days):

```
<venv>/bin/python -m pytest tests/direct/test_frost_cover_attestation.py -q
```

Lint:

```
<venv>/bin/genvm-lint check contracts/FrostCoverAttestation.py
```

The `examples/` directory holds small realistic source fixtures
(Berlin, 2024-01-15: Open-Meteo `temperature_2m_min` -4.3, NASA
POWER `T2M_MIN` -2.64) used by the direct tests. They are test
fixtures, not live sources — on StudioNet the contract fetches
the real Open-Meteo and NASA POWER URLs it builds itself. The
worked example is in `DEPLOY_NOTES.md`.
