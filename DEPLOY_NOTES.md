# Deploy notes — Frost Cover Attestation

## Constructor

The constructor takes **no arguments**. Deploy with the constructor
fields empty. The first policy created will be id 1.

Target network: **StudioNet** (chain id 61999), via
https://studio.genlayer.com/contracts. Use only Studio's built-in
test accounts, and claim from the faucet first so the funding
account holds enough testnet GEN for the policies below (5 + 5 + 3
+ 5 GEN of payouts, plus gas; cancelled and expired payouts come
back). Never use a personal wallet for this checklist.

One thing to notice while running it: **you never pass a URL
anywhere.** `request_attestation` takes only a policy id. The
contract builds both source URLs itself from the policy's stored
coordinates and covered date. That is the point of the design —
nobody can steer the attestation to a warmer town or a different
day.

## Example policy: Berlin, 2024-01-15 frost night

A real past frost night, so the attestation has a known answer.
For Berlin (52.52, 13.41) on 2024-01-15, measured 2026-12-14:

- Open-Meteo archive `temperature_2m_min`: **-4.3 °C**
- NASA POWER `T2M_MIN`: **-2.64 °C**

The agreed reading is the maximum of the two, in tenths: max(-43,
-26) = **-26** (-2.6 °C). Reanalysis values can be revised
slightly over time, so the raw tokens may drift a little; the
agreed value is always the maximum of the two current readings,
and the thresholds below are chosen with margin on both sides.

Amounts are whole GEN for `payout_gen`; the contract converts to
atto GEN (1 GEN = 10^18) and the attached value must equal the
payout exactly.

- Latitude (microdegrees): `52520000` (52.52 deg)
- Longitude (microdegrees): `13410000` (13.41 deg)
- Covered date: `1705276800` (2024-01-15 00:00:00 UTC)
- Frost threshold (tenths): `-20` (-2.0 °C)
- Payout: **5 GEN**
- Beneficiary: the insured test account (a second built-in
  account, so the payout is visible as a balance change)

For reference, the contract will build these two URLs from the
stored policy — you do not type them in:

- `https://archive-api.open-meteo.com/v1/archive?latitude=52.520000&longitude=13.410000&start_date=2024-01-15&end_date=2024-01-15&daily=temperature_2m_min&timezone=UTC`
- `https://power.larc.nasa.gov/api/temporal/daily/point?parameters=T2M_MIN&community=AG&longitude=13.410000&latitude=52.520000&start=20240115&end=20240115&format=JSON`

## Checklist

Run the steps in order, from the insurer account unless stated
otherwise. After each step, check the state with the view noted.

### 1. `create_policy` — happy path

Call with the example values above and 5 GEN attached.

- Expected: returns policy id `1`, `status` `ACTIVE`,
  `payout_amount` `5000000000000000000`, `locked`
  `5000000000000000000`.
- Verify with `get_policy(1)`: `insurer` is your account,
  `beneficiary` is the insured account, `lat_micro` is `52520000`,
  `lon_micro` is `13410000`, `covered_date` is `1705276800`,
  `threshold_tenths` is `-20`, `status` is `ACTIVE`, `attempts`
  is `0`, `has_observation` is `0`, `sources` is `[]`.
- Verify with `list_policies()`: one policy, id `1`.
- Verify with `stats()`: `policies` is `1`, `active` is `1`,
  `paid` is `0`, `total_paid` is `0`.

### 2. `create_policy` — rejection cases (optional, costs gas each)

- Value 4 GEN with payout 5 GEN: reverts with
  `[EXPECTED] locked value must equal the payout amount`.
- Payout 0 GEN: reverts with
  `[EXPECTED] payout must be greater than zero`.
- Threshold -601 or 301: reverts with
  `[EXPECTED] frost threshold must be between -600 and 300 tenths`.
- Covered date `1705280400` (2024-01-15 01:00 UTC, not midnight):
  reverts with `[EXPECTED] covered date must be UTC midnight`.
- Latitude 90000001: reverts with
  `[EXPECTED] latitude must be between -90000000 and 90000000 microdegrees`.
- Zero beneficiary: reverts with
  `[EXPECTED] beneficiary must not be the zero address`.

### 3. `request_attestation` — covered day not ended yet

Create a second policy with the example values except a covered
date in the future: `1799971200` (2027-01-15 00:00:00 UTC),
payout still 5 GEN. This is policy `2`; keep it for step 7.

- Call `request_attestation(2)`: reverts with
  `[EXPECTED] covered day has not ended yet`.
- Call `request_attestation(999)`: reverts with
  `[EXPECTED] policy does not exist`.
- Verify with `get_policy(2)`: still `ACTIVE`, `attempts` `0`,
  `locked` `5000000000000000000`.

### 4. `request_attestation` — Berlin frost night pays 5 GEN

Call `request_attestation(1)` from any account. No URL argument —
just the policy id. This is the consensus call, so it takes longer
than the other writes.

- Expected: returns `status` `PAID`, `outcome` `PAID`,
  `open_meteo_tenths` `-43`, `nasa_tenths` `-26`,
  `agreed_tenths` `-26`, `sources_loaded` `2`, `attempts` `1`.
  (If reanalysis has revised a reading since 2026-12-14, the raw
  tokens and tenths move together; agreed is still the maximum of
  the two, and at or below -20 it still pays.)
- Verify with `get_policy(1)`: `status` is `PAID`,
  `open_meteo_raw` and `nasa_raw` hold the transcribed tokens
  (expected `"-4.3"` and `"-2.64"`), `last_agreed_tenths` is
  `-26`, `sources` lists the two contract-built URLs above,
  `attested_at` is recent, `locked` is `0`, `payout_amount` is
  still `5000000000000000000`.
- Verify with `stats()`: `paid` is `1`, `total_paid` is
  `5000000000000000000`.
- Verify the **beneficiary account balance** increased by 5 GEN.
  (Direct-mode tests cannot check this; Studio is where the
  transfer is real.)
- If the attestation comes back `UNDETERMINED` or keeps failing
  consensus: retry once — consensus rounds occasionally fail on
  the network, and a single retry is the expected path, not a code
  problem.
- Negative check, a second `request_attestation(1)` reverts with
  `[EXPECTED] policy is not active`.
- Negative check, `cancel_policy(1)` reverts with
  `[EXPECTED] policy is not active`.
- Negative check, `expire_policy(1)` reverts with
  `[EXPECTED] policy cannot expire in its current status`.

### 5. `request_attestation` — no-payout path (threshold -50)

Create a third policy with the Berlin values but threshold `-50`
(-5.0 °C) and 3 GEN attached, then call `request_attestation(3)`.
The covered day is long past the 7-day finalize wait, so the
above-threshold reading settles immediately.

- Expected: returns `status` `NO_PAYOUT`, `outcome` `NO_PAYOUT`,
  `agreed_tenths` `-26`.
- Verify with `get_policy(3)`: `status` is `NO_PAYOUT`,
  `last_agreed_tenths` is `-26`, `locked` is still
  `3000000000000000000` — the funds stay locked.
- Verify with `stats()`: `no_payout` is `1`, `paid` is still `1`,
  `total_paid` is still `5000000000000000000`.
- Negative check, a second `request_attestation(3)` reverts with
  `[EXPECTED] policy is not active`.

### 6. `expire_policy` — NO_PAYOUT policy refunds after 30 days

Policy 3's covered day was 2024-01-15, so covered day + 30 days is
long past. Call `expire_policy(3)` from any account.

- Expected: returns `status` `EXPIRED`, `refunded`
  `3000000000000000000`.
- Verify with `get_policy(3)`: `status` is `EXPIRED`, `locked`
  is `0`.
- Verify the **insurer account balance** increased by 3 GEN.
- Verify with `stats()`: `expired` is `1`, `no_payout` is `0`.
- Negative check, `expire_policy(3)` again reverts with
  `[EXPECTED] policy cannot expire in its current status`.

### 7. `cancel_policy` — after the covered day it reverts; before, it refunds

Create a fourth policy with the Berlin values (covered date
`1705276800`, in the past) and 5 GEN attached.

- Call `cancel_policy(4)` from the insurer account: reverts with
  `[EXPECTED] policy cannot be cancelled once the covered day has started`.
  The frost night already happened; the insurer cannot pull the
  cover back. Verify `get_policy(4)` is still `ACTIVE` with
  `locked` `5000000000000000000`.
- Clean it up with `expire_policy(4)` (covered day + 30 days is
  long past): expect `status` `EXPIRED`, `refunded`
  `5000000000000000000`, insurer balance up 5 GEN.
- Policy 2 covers a future day (2027-01-15), so it can still be
  cancelled. First call `cancel_policy(2)` from any account other
  than the insurer: reverts with
  `[EXPECTED] only the insurer can cancel a policy`.
- Then call `cancel_policy(2)` from the insurer account: expect
  `status` `CANCELLED`, `refunded` `5000000000000000000`, insurer
  balance up 5 GEN. Verify `get_policy(2)`: `status` `CANCELLED`,
  `locked` `0`.
- Negative check, `expire_policy(2)` now reverts with
  `[EXPECTED] policy cannot expire in its current status`.

### 8. Views

- `list_policies()`: four policies, ids `[1, 2, 3, 4]`, in
  creation order, with statuses `PAID`, `CANCELLED`, `EXPIRED`,
  `EXPIRED`.
- `stats()`: `policies` is `4`, `active` is `0`, `paid` is `1`,
  `no_payout` is `0`, `cancelled` is `1`, `expired` is `2`,
  `total_paid` is `5000000000000000000`.

## After deploy

- Record the deployed address and the explorer link
  (explorer-studio.genlayer.com) for the submission.
- Keep the insurer account funded with a little extra GEN for the
  attestation calls (consensus rounds cost more gas than plain
  writes).
- If an attestation comes back `UNDETERMINED` or keeps failing
  consensus on Studio, retry once before concluding anything about
  the contract. The two bound sources are plain-GET JSON APIs; a
  transient failure from either one fails the round closed and the
  policy stays ACTIVE, ready to retry.
