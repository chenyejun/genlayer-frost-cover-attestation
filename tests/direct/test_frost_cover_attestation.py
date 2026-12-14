"""Direct-mode tests for FrostCoverAttestation.

Runs the contract in-process with mocked web and LLM responses
(gltest.direct). Two direct-mode limits shape what is asserted here:

- Value movement is NOT simulated: emit_transfer is a no-op in direct
  mode, so payment is asserted through on-chain state (policy PAID,
  locked, stats total_paid) rather than balances. The Studio
  checklist in DEPLOY_NOTES.md covers verifying the real transfer
  after deploy.
- Only the leader of a consensus round runs; the validator is captured,
  not executed. Agreement and disagreement are tested explicitly with
  vm.run_validator() after (re)registering the mocks, which is how
  the validator's view of the sources is simulated. A tampered
  leader_result checks that the validator rejects a result whose
  tenths its own raw tokens do not support.

The web mocks are registered for the exact URLs the contract is
expected to build from the stored coordinates and covered date, so
every attestation test also proves the URL construction: if the
contract built a different address, no mock would match.

Every test body runs inside `with vm.activate():`. The context
manager's exit evicts the SDK modules, which resets the runner's
one-contract-per-process registration — without it, the second
deploy_contract in the same pytest process fails with
"only one contract is allowed".
"""

import json
import re
from pathlib import Path

from gltest.direct import VMContext, create_address, deploy_contract

from tests.direct.conftest import to_hex

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "contracts" / "FrostCoverAttestation.py"
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"

ONE_GEN = 10**18

# Berlin, 2024-01-15: Open-Meteo archive daily minimum -4.3 C,
# NASA POWER T2M_MIN -2.64 C (measured 2026-12-14). Agreed reading
# is the maximum of the two: -26 tenths.
LAT_BERLIN = 52520000
LON_BERLIN = 13410000
COVERED = 1705276800  # 2024-01-15T00:00:00Z
URL_OPEN_METEO = (
    "https://archive-api.open-meteo.com/v1/archive?latitude=52.520000"
    "&longitude=13.410000&start_date=2024-01-15&end_date=2024-01-15"
    "&daily=temperature_2m_min&timezone=UTC"
)
URL_NASA = (
    "https://power.larc.nasa.gov/api/temporal/daily/point?parameters=T2M_MIN"
    "&community=AG&longitude=13.410000&latitude=52.520000"
    "&start=20240115&end=20240115&format=JSON"
)

# Default warp: the day after the covered day, so attestation is
# allowed but the 7-day finalize wait has not passed.
WARP = "2024-01-16T00:00:00Z"
FUTURE_COVERED = 1706745600  # 2024-02-01T00:00:00Z


def _fixture(name):
    return (EXAMPLES / name).read_text()


def _answer(open_meteo_raw="-4.3", nasa_raw="-2.64"):
    """One mocked model answer: the two raw tokens, transcribed."""
    return {"open_meteo_raw": open_meteo_raw, "nasa_raw": nasa_raw}


def _setup():
    """Fresh VM warped to a fixed time."""
    vm = VMContext()
    vm.warp(WARP)
    return vm


def _deploy(vm):
    """Deploy the contract and mint test addresses.

    Addresses must be created AFTER deploy: create_address imports
    Address from the genlayer SDK, which only becomes importable once
    deploy_contract has put the SDK on sys.path. Created earlier, it
    silently falls back to raw bytes, which the contract's Address
    storage rejects.
    """
    contract = deploy_contract(CONTRACT_PATH, vm)
    insurer = create_address("insurer")
    beneficiary = create_address("beneficiary")
    stranger = create_address("stranger")
    return contract, insurer, beneficiary, stranger


def _create_policy(
    contract,
    vm,
    insurer,
    beneficiary,
    lat=LAT_BERLIN,
    lon=LON_BERLIN,
    covered_date=COVERED,
    threshold=-20,
    payout_gen=5,
    value=None,
):
    vm.sender = insurer
    vm.value = payout_gen * ONE_GEN if value is None else value
    policy_id = contract.create_policy(
        lat, lon, covered_date, threshold, payout_gen, beneficiary
    )["policy_id"]
    vm.value = 0
    return policy_id


def _mock_attest(vm, answer, bodies=None, statuses=None):
    """Register source bodies and one LLM transcription for a round.

    bodies maps URL -> body string (default: the Berlin fixtures).
    statuses optionally maps URL -> HTTP status (default 200).
    """
    vm.clear_mocks()
    if bodies is None:
        bodies = {
            URL_OPEN_METEO: _fixture("open-meteo-berlin.json"),
            URL_NASA: _fixture("nasa-power-berlin.json"),
        }
    statuses = statuses or {}
    for url, body in bodies.items():
        vm.mock_web(re.escape(url), {"status": statuses.get(url, 200), "body": body})
    vm.mock_llm("transcribing daily minimum temperatures", json.dumps(answer))


# -- create_policy -------------------------------------------------------


def test_create_policy_stores_policy():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        policy_id = _create_policy(contract, vm, insurer, beneficiary)

        assert policy_id == 1
        policy = contract.get_policy(1)
        assert policy["insurer"] == to_hex(insurer)
        assert policy["beneficiary"] == to_hex(beneficiary)
        assert policy["lat_micro"] == LAT_BERLIN
        assert policy["lon_micro"] == LON_BERLIN
        assert policy["covered_date"] == COVERED
        assert policy["threshold_tenths"] == -20
        assert policy["payout_amount"] == 5 * ONE_GEN
        assert policy["locked"] == 5 * ONE_GEN
        assert policy["status"] == "ACTIVE"
        assert policy["open_meteo_raw"] == ""
        assert policy["nasa_raw"] == ""
        assert policy["has_observation"] == 0
        assert policy["attempts"] == 0
        assert policy["last_attempt_at"] == 0
        assert policy["sources"] == []
        assert policy["created_at"] > 0
        assert policy["attested_at"] == 0


def test_create_policy_accepts_studio_form_shapes():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        # Studio's write form sends numbers as JSON strings (signed
        # ones included) and the beneficiary as a plain int.
        vm.sender = insurer
        vm.value = 5 * ONE_GEN
        policy_id = contract.create_policy(
            "-33680000",
            "-70660000",
            str(COVERED),
            "-20",
            "5",
            int(to_hex(beneficiary), 16),
        )["policy_id"]
        vm.value = 0

        assert policy_id == 1
        policy = contract.get_policy(1)
        assert policy["lat_micro"] == -33680000
        assert policy["lon_micro"] == -70660000
        assert policy["covered_date"] == COVERED
        assert policy["threshold_tenths"] == -20
        assert policy["beneficiary"] == to_hex(beneficiary)


def test_create_policy_rejects_value_mismatch():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        vm.sender = insurer
        vm.value = 4 * ONE_GEN
        with vm.expect_revert("[EXPECTED] locked value must equal the payout amount"):
            contract.create_policy(LAT_BERLIN, LON_BERLIN, COVERED, -20, 5, beneficiary)
        vm.value = 0
        assert contract.stats()["policies"] == 0


def test_create_policy_rejects_zero_payout():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        vm.sender = insurer
        vm.value = 0
        with vm.expect_revert("[EXPECTED] payout must be greater than zero"):
            contract.create_policy(LAT_BERLIN, LON_BERLIN, COVERED, -20, 0, beneficiary)
        vm.value = 0


def test_create_policy_rejects_threshold_out_of_range():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        for bad_threshold in (-601, 301):
            vm.sender = insurer
            vm.value = 5 * ONE_GEN
            with vm.expect_revert("[EXPECTED] frost threshold must be between -600 and 300 tenths"):
                contract.create_policy(
                    LAT_BERLIN, LON_BERLIN, COVERED, bad_threshold, 5, beneficiary
                )
            vm.value = 0
        assert contract.stats()["policies"] == 0


def test_create_policy_rejects_bad_location():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        vm.sender = insurer
        vm.value = 5 * ONE_GEN
        with vm.expect_revert("[EXPECTED] latitude must be between -90000000 and 90000000 microdegrees"):
            contract.create_policy(90000001, LON_BERLIN, COVERED, -20, 5, beneficiary)
        with vm.expect_revert("[EXPECTED] latitude must be between -90000000 and 90000000 microdegrees"):
            contract.create_policy(-90000001, LON_BERLIN, COVERED, -20, 5, beneficiary)
        with vm.expect_revert("[EXPECTED] longitude must be between -180000000 and 180000000 microdegrees"):
            contract.create_policy(LAT_BERLIN, 180000001, COVERED, -20, 5, beneficiary)
        with vm.expect_revert("[EXPECTED] longitude must be between -180000000 and 180000000 microdegrees"):
            contract.create_policy(LAT_BERLIN, -180000001, COVERED, -20, 5, beneficiary)
        vm.value = 0


def test_create_policy_rejects_non_midnight_covered_date():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        vm.sender = insurer
        vm.value = 5 * ONE_GEN
        with vm.expect_revert("[EXPECTED] covered date must be UTC midnight"):
            contract.create_policy(LAT_BERLIN, LON_BERLIN, COVERED + 3600, -20, 5, beneficiary)
        with vm.expect_revert("[EXPECTED] covered date must be UTC midnight"):
            contract.create_policy(LAT_BERLIN, LON_BERLIN, COVERED - 1, -20, 5, beneficiary)
        vm.value = 0


def test_create_policy_rejects_zero_beneficiary():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        vm.sender = insurer
        vm.value = 5 * ONE_GEN
        with vm.expect_revert("[EXPECTED] beneficiary must not be the zero address"):
            contract.create_policy(LAT_BERLIN, LON_BERLIN, COVERED, -20, 5, 0)
        vm.value = 0


# -- request_attestation: preconditions -----------------------------------


def test_request_attestation_before_day_end_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, covered_date=FUTURE_COVERED)

        with vm.expect_revert("[EXPECTED] covered day has not ended yet"):
            contract.request_attestation(1)
        assert contract.get_policy(1)["status"] == "ACTIVE"

        # Midday on the covered day itself is still too early.
        _create_policy(contract, vm, insurer, beneficiary)
        vm.warp("2024-01-15T12:00:00Z")
        with vm.expect_revert("[EXPECTED] covered day has not ended yet"):
            contract.request_attestation(2)
        assert contract.get_policy(2)["status"] == "ACTIVE"


def test_request_attestation_unknown_policy_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)

        with vm.expect_revert("[EXPECTED] policy does not exist"):
            contract.request_attestation(999)


# -- request_attestation: settlement --------------------------------------


def test_attestation_paid_path_berlin():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-20)
        _mock_attest(vm, _answer())

        # Anyone may call; the caller decides nothing.
        vm.sender = stranger
        result = contract.request_attestation(1)

        assert result["policy_id"] == 1
        assert result["status"] == "PAID"
        assert result["outcome"] == "PAID"
        assert result["open_meteo_tenths"] == -43
        assert result["nasa_tenths"] == -26
        # Agreed is the maximum of the two: both sources reached -2.0 C.
        assert result["agreed_tenths"] == -26
        assert result["sources_loaded"] == 2
        assert result["attempts"] == 1

        policy = contract.get_policy(1)
        assert policy["status"] == "PAID"
        assert policy["open_meteo_raw"] == "-4.3"
        assert policy["nasa_raw"] == "-2.64"
        assert policy["open_meteo_tenths"] == -43
        assert policy["nasa_tenths"] == -26
        assert policy["last_agreed_tenths"] == -26
        assert policy["has_observation"] == 1
        assert policy["attempts"] == 1
        assert policy["last_attempt_at"] > 0
        assert policy["sources"] == [URL_OPEN_METEO, URL_NASA]
        assert policy["attested_at"] > 0
        assert policy["attested_by"] == to_hex(stranger)
        # The locked payout moved to the beneficiary; the original
        # payout amount stays on the record.
        assert policy["locked"] == 0
        assert policy["payout_amount"] == 5 * ONE_GEN
        stats = contract.stats()
        assert stats["paid"] == 1
        assert stats["total_paid"] == 5 * ONE_GEN


def test_attestation_threshold_boundary_pays():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        # Agreed -26 exactly at the threshold pays.
        _create_policy(contract, vm, insurer, beneficiary, threshold=-26)
        _mock_attest(vm, _answer())

        result = contract.request_attestation(1)

        assert result["status"] == "PAID"
        assert result["agreed_tenths"] == -26
        assert contract.get_policy(1)["locked"] == 0


def test_attestation_no_payout_after_finalize_wait():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-50)
        # Covered day + 7 days exactly: an above-threshold reading
        # now settles instead of only being observed.
        vm.warp("2024-01-22T00:00:00Z")
        _mock_attest(vm, _answer())

        result = contract.request_attestation(1)

        assert result["status"] == "NO_PAYOUT"
        assert result["outcome"] == "NO_PAYOUT"
        assert result["agreed_tenths"] == -26

        policy = contract.get_policy(1)
        assert policy["status"] == "NO_PAYOUT"
        assert policy["last_agreed_tenths"] == -26
        assert policy["attested_at"] > 0
        # The funds stay locked until expiry.
        assert policy["locked"] == 5 * ONE_GEN
        stats = contract.stats()
        assert stats["no_payout"] == 1
        assert stats["paid"] == 0
        assert stats["total_paid"] == 0


def test_attestation_max_across_sources_rules():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        # Open-Meteo alone (-43) is below the -30 threshold, but the
        # agreed maximum (-26) is above it: no payout. One cold
        # source cannot trigger a payout on its own.
        _create_policy(contract, vm, insurer, beneficiary, threshold=-30)
        vm.warp("2024-01-22T00:00:00Z")
        _mock_attest(vm, _answer())

        result = contract.request_attestation(1)

        assert result["status"] == "NO_PAYOUT"
        assert result["agreed_tenths"] == -26
        assert contract.get_policy(1)["locked"] == 5 * ONE_GEN


def test_attestation_observes_then_retry_pays_after_revision():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-30)
        # Warp is covered day + 1 day: reanalysis data is still
        # settling, so an above-threshold reading only records an
        # observation and the policy stays ACTIVE.
        _mock_attest(vm, _answer())

        result = contract.request_attestation(1)

        assert result["status"] == "ACTIVE"
        assert result["outcome"] == "OBSERVED"
        assert result["agreed_tenths"] == -26
        assert result["attempts"] == 1
        policy = contract.get_policy(1)
        assert policy["status"] == "ACTIVE"
        assert policy["last_agreed_tenths"] == -26
        assert policy["attempts"] == 1
        assert policy["last_attempt_at"] > 0
        assert policy["attested_at"] == 0
        assert policy["locked"] == 5 * ONE_GEN

        # NASA POWER revises its reading colder; the retry pays.
        _mock_attest(vm, _answer(nasa_raw="-3.64"))
        result = contract.request_attestation(1)

        assert result["status"] == "PAID"
        assert result["outcome"] == "PAID"
        assert result["agreed_tenths"] == -36
        assert result["attempts"] == 2
        policy = contract.get_policy(1)
        assert policy["status"] == "PAID"
        assert policy["nasa_raw"] == "-3.64"
        assert policy["attempts"] == 2
        assert policy["locked"] == 0


def test_raw_token_rounding_half_away_from_zero():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        cases = [
            # (open_meteo_raw, nasa_raw, om_tenths, nasa_tenths, agreed)
            ("-2.64", "-2.65", -26, -27, -26),
            ("2.65", "2.64", 27, 26, 27),
            ("-2.65", "-2.65", -27, -27, -27),
            ("-4", "-4.30", -40, -43, -40),
        ]
        for index, (om_raw, nasa_raw, om_tenths, nasa_tenths, agreed) in enumerate(cases):
            # Threshold 300 (30.0 C) so every case pays and settles.
            _create_policy(contract, vm, insurer, beneficiary, threshold=300)
            _mock_attest(vm, _answer(om_raw, nasa_raw))
            result = contract.request_attestation(index + 1)
            assert result["open_meteo_tenths"] == om_tenths
            assert result["nasa_tenths"] == nasa_tenths
            assert result["agreed_tenths"] == agreed
            assert result["status"] == "PAID"


def test_attestation_fill_and_null_fail_closed():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-20)

        # NASA fill value: no reading yet, nothing settles.
        _mock_attest(vm, _answer(nasa_raw="-999"))
        with vm.expect_revert("[TRANSIENT]"):
            contract.request_attestation(1)

        # Open-Meteo null: same.
        _mock_attest(vm, _answer(open_meteo_raw="null"))
        with vm.expect_revert("[TRANSIENT]"):
            contract.request_attestation(1)

        policy = contract.get_policy(1)
        assert policy["status"] == "ACTIVE"
        assert policy["attempts"] == 0
        assert policy["has_observation"] == 0
        assert policy["locked"] == 5 * ONE_GEN


def test_attestation_source_failures_fail_closed():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-20)

        # NASA temporarily unavailable.
        _mock_attest(
            vm,
            _answer(),
            bodies={URL_OPEN_METEO: _fixture("open-meteo-berlin.json"), URL_NASA: ""},
            statuses={URL_NASA: 503},
        )
        with vm.expect_revert("[TRANSIENT]"):
            contract.request_attestation(1)

        # Open-Meteo rejects the request.
        _mock_attest(
            vm,
            _answer(),
            bodies={URL_OPEN_METEO: "", URL_NASA: _fixture("nasa-power-berlin.json")},
            statuses={URL_OPEN_METEO: 404},
        )
        with vm.expect_revert("[EXTERNAL]"):
            contract.request_attestation(1)

        # A response without the temperature key is not evidence.
        _mock_attest(
            vm,
            _answer(),
            bodies={URL_OPEN_METEO: "{}", URL_NASA: _fixture("nasa-power-berlin.json")},
        )
        with vm.expect_revert("[EXTERNAL]"):
            contract.request_attestation(1)

        assert contract.get_policy(1)["status"] == "ACTIVE"
        assert contract.get_policy(1)["attempts"] == 0


def test_double_attestation_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-20)
        _mock_attest(vm, _answer())
        contract.request_attestation(1)
        assert contract.get_policy(1)["status"] == "PAID"

        _mock_attest(vm, _answer())
        with vm.expect_revert("[EXPECTED] policy is not active"):
            contract.request_attestation(1)


def test_attestation_after_no_payout_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-50)
        vm.warp("2024-01-22T00:00:00Z")
        _mock_attest(vm, _answer())
        contract.request_attestation(1)
        assert contract.get_policy(1)["status"] == "NO_PAYOUT"

        _mock_attest(vm, _answer())
        with vm.expect_revert("[EXPECTED] policy is not active"):
            contract.request_attestation(1)


def test_attestation_negative_coordinates_and_leap_day_urls():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        # Santiago, Chile, on leap day 2024-02-29. The mocks only
        # match if the contract formats signed microdegrees and the
        # civil date exactly right.
        covered = 1709164800  # 2024-02-29T00:00:00Z
        _create_policy(
            contract, vm, insurer, beneficiary,
            lat=-33680000, lon=-70660000, covered_date=covered, threshold=0,
        )
        vm.warp("2024-03-01T00:00:00Z")
        url_om = (
            "https://archive-api.open-meteo.com/v1/archive?latitude=-33.680000"
            "&longitude=-70.660000&start_date=2024-02-29&end_date=2024-02-29"
            "&daily=temperature_2m_min&timezone=UTC"
        )
        url_nasa = (
            "https://power.larc.nasa.gov/api/temporal/daily/point?parameters=T2M_MIN"
            "&community=AG&longitude=-70.660000&latitude=-33.680000"
            "&start=20240229&end=20240229&format=JSON"
        )
        _mock_attest(
            vm,
            _answer("-1.5", "-0.5"),
            bodies={
                url_om: _fixture("open-meteo-berlin.json"),
                url_nasa: _fixture("nasa-power-berlin.json"),
            },
        )

        result = contract.request_attestation(1)

        assert result["status"] == "PAID"
        assert result["agreed_tenths"] == -5
        assert contract.get_policy(1)["sources"] == [url_om, url_nasa]


# -- consensus agreement -------------------------------------------------


def test_validator_agrees_with_leader():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-20)
        _mock_attest(vm, _answer())
        contract.request_attestation(1)

        # Replays the captured validator with the same mocks.
        assert vm.run_validator() is True


def test_validator_disagrees_on_tenths():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-20)
        _mock_attest(vm, _answer())
        contract.request_attestation(1)

        # The validator transcribes NASA as -3.64 instead of -2.64.
        _mock_attest(vm, _answer(nasa_raw="-3.64"))

        assert vm.run_validator() is False


def test_validator_rejects_tenths_inconsistent_with_raw():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-20)
        _mock_attest(vm, _answer())
        contract.request_attestation(1)

        base = {
            "sources": [URL_OPEN_METEO, URL_NASA],
            "sources_loaded": 2,
            "open_meteo_raw": "-4.3",
            "nasa_raw": "-2.64",
            "open_meteo_tenths": -43,
            "nasa_tenths": -26,
            "agreed_tenths": -26,
        }
        assert vm.run_validator(leader_result=dict(base)) is True

        # NASA tenths the raw token does not support.
        tampered = dict(base, nasa_tenths=-99, agreed_tenths=-43)
        assert vm.run_validator(leader_result=tampered) is False

        # Agreed value is the minimum, not the maximum.
        tampered = dict(base, agreed_tenths=-43)
        assert vm.run_validator(leader_result=tampered) is False

        # A fill token dressed up as a reading.
        tampered = dict(base, nasa_raw="-999", nasa_tenths=-9990, agreed_tenths=-43)
        assert vm.run_validator(leader_result=tampered) is False

        # Sources other than the two contract-built URLs.
        tampered = dict(base, sources=[URL_OPEN_METEO, "https://example.org/warm.json"])
        assert vm.run_validator(leader_result=tampered) is False


def test_bad_model_answers_are_llm_errors():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-20)

        bad_answers = [
            "not an object",
            {"open_meteo_raw": "-4.3"},  # nasa_raw missing
            {"open_meteo_raw": -4.3, "nasa_raw": "-2.64"},  # not a string
            _answer(open_meteo_raw="cold"),  # not a number token
            _answer(nasa_raw="-2.64 C"),  # trailing junk
            _answer(nasa_raw="9999"),  # implausible temperature
        ]
        for bad in bad_answers:
            _mock_attest(vm, bad)
            with vm.expect_revert("[LLM_ERROR]"):
                contract.request_attestation(1)

        assert contract.get_policy(1)["status"] == "ACTIVE"
        assert contract.get_policy(1)["attempts"] == 0


# -- cancel_policy ---------------------------------------------------------


def test_cancel_policy_before_covered_day():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, covered_date=FUTURE_COVERED)

        vm.sender = insurer
        result = contract.cancel_policy(1)

        assert result["status"] == "CANCELLED"
        assert result["refunded"] == 5 * ONE_GEN
        policy = contract.get_policy(1)
        assert policy["status"] == "CANCELLED"
        assert policy["locked"] == 0
        assert policy["payout_amount"] == 5 * ONE_GEN


def test_cancel_policy_after_covered_day_starts_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)

        # Warp is the day after the covered day: the frost night is
        # already known, the insurer cannot pull the cover back.
        vm.sender = insurer
        with vm.expect_revert(
            "[EXPECTED] policy cannot be cancelled once the covered day has started"
        ):
            contract.cancel_policy(1)

        # Exactly at covered-day midnight is already too late.
        vm.warp("2024-01-15T00:00:00Z")
        with vm.expect_revert(
            "[EXPECTED] policy cannot be cancelled once the covered day has started"
        ):
            contract.cancel_policy(1)
        assert contract.get_policy(1)["status"] == "ACTIVE"
        assert contract.get_policy(1)["locked"] == 5 * ONE_GEN


def test_cancel_policy_only_by_insurer():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, covered_date=FUTURE_COVERED)

        vm.sender = stranger
        with vm.expect_revert("[EXPECTED] only the insurer can cancel a policy"):
            contract.cancel_policy(1)
        vm.sender = beneficiary
        with vm.expect_revert("[EXPECTED] only the insurer can cancel a policy"):
            contract.cancel_policy(1)
        assert contract.get_policy(1)["status"] == "ACTIVE"


def test_cancel_policy_after_settlement_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-20)
        _mock_attest(vm, _answer())
        contract.request_attestation(1)
        assert contract.get_policy(1)["status"] == "PAID"

        vm.sender = insurer
        with vm.expect_revert("[EXPECTED] policy is not active"):
            contract.cancel_policy(1)


def test_cancel_policy_twice_and_unknown_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, covered_date=FUTURE_COVERED)

        vm.sender = insurer
        contract.cancel_policy(1)
        with vm.expect_revert("[EXPECTED] policy is not active"):
            contract.cancel_policy(1)
        with vm.expect_revert("[EXPECTED] policy does not exist"):
            contract.cancel_policy(999)


# -- expire_policy ---------------------------------------------------------


def test_expire_active_policy_after_30_days():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        # Covered day + 30 days exactly.
        vm.warp("2024-02-14T00:00:00Z")

        vm.sender = stranger
        result = contract.expire_policy(1)

        assert result["status"] == "EXPIRED"
        assert result["refunded"] == 5 * ONE_GEN
        policy = contract.get_policy(1)
        assert policy["status"] == "EXPIRED"
        assert policy["locked"] == 0


def test_expire_policy_after_no_payout():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-50)
        vm.warp("2024-01-22T00:00:00Z")
        _mock_attest(vm, _answer())
        contract.request_attestation(1)
        assert contract.get_policy(1)["status"] == "NO_PAYOUT"

        vm.warp("2024-02-14T00:00:00Z")
        vm.sender = stranger
        result = contract.expire_policy(1)

        assert result["status"] == "EXPIRED"
        assert result["refunded"] == 5 * ONE_GEN
        assert contract.get_policy(1)["locked"] == 0


def test_expire_policy_too_early_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary)
        # Covered day + 29 days: one day short.
        vm.warp("2024-02-13T00:00:00Z")

        vm.sender = stranger
        with vm.expect_revert("[EXPECTED] policy cannot expire yet"):
            contract.expire_policy(1)
        assert contract.get_policy(1)["status"] == "ACTIVE"


def test_expire_paid_or_cancelled_policy_reverts():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-20)
        _create_policy(contract, vm, insurer, beneficiary, covered_date=FUTURE_COVERED)
        _mock_attest(vm, _answer())
        contract.request_attestation(1)
        assert contract.get_policy(1)["status"] == "PAID"

        vm.sender = insurer
        contract.cancel_policy(2)
        assert contract.get_policy(2)["status"] == "CANCELLED"

        vm.warp("2024-03-15T00:00:00Z")
        vm.sender = stranger
        with vm.expect_revert("[EXPECTED] policy cannot expire in its current status"):
            contract.expire_policy(1)
        with vm.expect_revert("[EXPECTED] policy cannot expire in its current status"):
            contract.expire_policy(2)
        with vm.expect_revert("[EXPECTED] policy does not exist"):
            contract.expire_policy(999)


# -- views -----------------------------------------------------------------


def test_views_and_stats():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-20)
        _create_policy(contract, vm, insurer, beneficiary, threshold=-50, payout_gen=3)
        _create_policy(contract, vm, insurer, beneficiary, covered_date=FUTURE_COVERED)
        _create_policy(contract, vm, insurer, beneficiary, covered_date=FUTURE_COVERED)

        _mock_attest(vm, _answer())
        contract.request_attestation(1)
        vm.warp("2024-01-22T00:00:00Z")
        _mock_attest(vm, _answer())
        contract.request_attestation(2)
        vm.sender = insurer
        contract.cancel_policy(3)

        policies = contract.list_policies()["policies"]
        assert len(policies) == 4
        assert [p["policy_id"] for p in policies] == [1, 2, 3, 4]
        assert policies[0]["status"] == "PAID"
        assert policies[1]["status"] == "NO_PAYOUT"
        assert policies[2]["status"] == "CANCELLED"
        assert policies[3]["status"] == "ACTIVE"
        assert policies[1]["payout_amount"] == 3 * ONE_GEN
        assert policies[1]["locked"] == 3 * ONE_GEN

        stats = contract.stats()
        assert stats["policies"] == 4
        assert stats["active"] == 1
        assert stats["paid"] == 1
        assert stats["no_payout"] == 1
        assert stats["cancelled"] == 1
        assert stats["expired"] == 0
        assert stats["total_paid"] == 5 * ONE_GEN

        with vm.expect_revert("[EXPECTED] policy does not exist"):
            contract.get_policy(999)


def test_stats_empty_contract():
    vm = _setup()
    with vm.activate():
        contract, insurer, beneficiary, stranger = _deploy(vm)

        stats = contract.stats()
        assert stats == {
            "policies": 0,
            "active": 0,
            "paid": 0,
            "no_payout": 0,
            "cancelled": 0,
            "expired": 0,
            "total_paid": 0,
        }
        assert contract.list_policies() == {"policies": []}
