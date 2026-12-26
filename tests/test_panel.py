"""Before/after panel. No network: every lookup is a fake.

The tests that matter most guard what cannot be repaired afterwards: an error
must never become "not registered", the sample must be repeatable, the "before"
files must never be overwritten, and a broken resolver must store nothing.
"""

from __future__ import annotations

import csv
import gzip
import json
import re
from collections.abc import Callable
from pathlib import Path

import dns.resolver
import pytest

from efaktura_radar import cli, panel
from efaktura_radar.orgnr import MOD11_WEIGHTS, is_valid
from efaktura_radar.panel import Company, Observation, PanelError, PanelStatus
from efaktura_radar.sml import SmlResult

ELMA = "https://smp.elma-smp.no/"
OTHER = "https://smp.example.org/"
DATA = Path(__file__).parent.parent / "data" / "foer-og-etter"

COLUMNS = (
    "organisasjonsnummer", "navn", "organisasjonsform.kode", "harRegistrertAntallAnsatte",
    "antallAnsatte", "registrertIMvaRegisteret", "konkurs", "underAvvikling",
    "underTvangsavviklingEllerTvangsopplosning",
)


def _orgnrs(count: int, start: int = 90000000) -> list[str]:
    """Valid, made-up organisation numbers in rising order."""
    found: list[str] = []
    base = start
    while len(found) < count:
        digits = str(base)
        rest = sum(int(d) * w for d, w in zip(digits, MOD11_WEIGHTS, strict=True)) % 11
        check = 0 if rest == 0 else 11 - rest
        if check < 10:
            found.append(f"{digits}{check}")
        base += 1
    return found


def _register(path: Path, rows: list[tuple[str, ...]]) -> Path:
    with gzip.open(path, "wt", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(COLUMNS)
        writer.writerows(rows)
    return path


def _row(orgnr: str, **changes: str) -> tuple[str, ...]:
    values = dict.fromkeys(COLUMNS, "false") | {
        "organisasjonsnummer": orgnr, "navn": "HEMMELIG AS", "organisasjonsform.kode": "AS",
        "antallAnsatte": "", "registrertIMvaRegisteret": "true",
    }
    return tuple((values | changes).values())


def _seen(orgnr: str, status: str, on_elma: bool | None = None) -> Observation:
    return Observation(orgnr, status, "", on_elma, "2026-12-24T12:00:00+00:00", 1, "")


def _yes(orgnr: str, url: str | None = ELMA) -> SmlResult:
    return SmlResult(orgnr, True, url, "host.example")


def _no(orgnr: str) -> SmlResult:
    return SmlResult(orgnr, False, None, "host.example")


def _failed(orgnr: str) -> SmlResult:
    return SmlResult(orgnr, False, None, "host.example", error="LifetimeTimeout")


# --- population and sample --------------------------------------------------


def test_frame_keeps_only_active_vat_registered_as(tmp_path: Path) -> None:
    a, b, c, d, e, f, g = _orgnrs(7)
    path = _register(tmp_path / "enheter.csv.gz", [
        _row(g),
        _row(a),
        _row(b, **{"organisasjonsform.kode": "ENK"}),
        _row(c, registrertIMvaRegisteret="false"),
        _row(d, konkurs="true"),
        _row(e, underAvvikling="true"),
        _row(f, underTvangsavviklingEllerTvangsopplosning="true"),
    ])
    frame = panel.read_frame(path)
    assert [x.orgnr for x in frame.companies] == [a, g]
    assert (frame.rows_in_file, frame.vat_registered_as) == (7, 5)


def test_frame_stops_when_a_needed_column_is_missing(tmp_path: Path) -> None:
    path = tmp_path / "enheter.csv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write("organisasjonsnummer,navn\n")
    with pytest.raises(PanelError, match="konkurs"):
        panel.read_frame(path)


@pytest.mark.parametrize(
    ("employees", "has_employees", "expected"),
    [
        ("", "false", "0"), ("0", "true", "0"),
        # Brønnøysund hides the exact number for 1-4 employees.
        ("", "true", "1-4"), ("4", "true", "1-4"),
        ("5", "true", "5-9"), ("9", "true", "5-9"),
        ("10", "true", "10-49"), ("49", "true", "10-49"), ("50", "true", "50+"),
    ],
)
def test_size_group(employees: str, has_employees: str, expected: str) -> None:
    assert panel.size_group(employees, has_employees) == expected


def test_draw_is_repeatable_and_locked() -> None:
    """If this fails, the stored sample can no longer be drawn again."""
    companies = [Company(o, "0") for o in _orgnrs(1000)]
    first = panel.draw_sample(companies, 5, panel.DEFAULT_SEED)
    assert first == panel.draw_sample(companies, 5, panel.DEFAULT_SEED)
    assert first != panel.draw_sample(companies, 5, panel.DEFAULT_SEED + 1)
    assert [companies.index(c) for c in first] == [117, 402, 776, 876, 983]


def test_draw_refuses_unsorted_input() -> None:
    companies = [Company(o, "0") for o in reversed(_orgnrs(10))]
    with pytest.raises(ValueError, match="sorted"):
        panel.draw_sample(companies, 2, 1)


# --- lookups ----------------------------------------------------------------


def test_error_is_retried_and_ends_as_unknown_not_as_no() -> None:
    calls: list[str] = []

    def always_fails(orgnr: str) -> SmlResult:
        calls.append(orgnr)
        return _failed(orgnr)

    (result,) = panel.measure(_orgnrs(1), always_fails, workers=1, attempts=3, pause=0)
    assert len(calls) == result.attempts == 3
    assert result.status == PanelStatus.UNKNOWN
    assert result.error == "LifetimeTimeout"


def test_retry_can_succeed() -> None:
    answers = iter([_failed, _yes])
    (result,) = panel.measure(_orgnrs(1), lambda o: next(answers)(o), workers=1, pause=0)
    assert (result.status, result.attempts, result.error) == (PanelStatus.REGISTERED, 2, "")
    assert (result.smp_host, result.on_elma) == ("smp.elma-smp.no", True)


def test_nxdomain_is_not_retried() -> None:
    (result,) = panel.measure(_orgnrs(1), _no, workers=1, pause=0)
    assert (result.status, result.attempts) == (PanelStatus.NOT_REGISTERED, 1)


def test_unreadable_record_is_registered_but_not_called_another_smp() -> None:
    (result,) = panel.measure(_orgnrs(1), lambda o: _yes(o, None), workers=1, pause=0)
    assert result.status == PanelStatus.REGISTERED
    assert result.on_elma is None


def test_concurrency_has_a_ceiling() -> None:
    with pytest.raises(ValueError, match="40"):
        panel.measure([], _no, workers=41)


class _FakeResolver(dns.resolver.Resolver):
    def __init__(self, answer: Callable[[], object]) -> None:
        super().__init__(configure=False)
        self._answer = answer

    def resolve(self, *args: object, **kwargs: object) -> object:  # type: ignore[override]
        return self._answer()


def _raise(exc: Exception) -> Callable[[], object]:
    def answer() -> object:
        raise exc

    return answer


def test_resolver_check_accepts_real_nxdomain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(panel, "resolve_smp", lambda o, **kw: _yes(o))
    panel.check_resolver(_FakeResolver(_raise(dns.resolver.NXDOMAIN())))


def test_resolver_that_invents_answers_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(panel, "resolve_smp", lambda o, **kw: _yes(o))
    with pytest.raises(PanelError, match="svarer på navn som ikke finnes"):
        panel.check_resolver(_FakeResolver(lambda: ["ad.example"]))


def test_resolver_that_misses_the_known_company_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(panel, "resolve_smp", lambda o, **kw: _no(o))
    with pytest.raises(PanelError, match=panel.KNOWN_REGISTERED):
        panel.check_resolver(_FakeResolver(_raise(dns.resolver.NXDOMAIN())))


# --- statistics -------------------------------------------------------------


def test_wilson_matches_published_example() -> None:
    """Newcombe (1998), 81 of 263: 0.2553 to 0.3662."""
    low, high = panel.wilson(81, 263)
    assert (round(low, 4), round(high, 4)) == (0.2553, 0.3662)
    assert panel.wilson(0, 0) == (0.0, 1.0)


def test_paired_change_by_hand() -> None:
    # gain = 41/1002, loss = 11/1002, centre = 30/1002
    change, low, high = panel.paired_change(new=40, lost=10, n=1000)
    assert change == pytest.approx(0.03)
    assert low == pytest.approx(0.015960, abs=1e-5)
    assert high == pytest.approx(0.043920, abs=1e-5)


def test_paired_change_without_changes_still_has_width() -> None:
    change, low, high = panel.paired_change(0, 0, 5000)
    assert change == 0
    assert low < 0 < high


def test_unknown_is_counted_but_left_out_of_the_share() -> None:
    a, b, c, d = _orgnrs(4)
    sample = [Company(a, "0"), Company(b, "0"), Company(c, "50+"), Company(d, "50+")]
    summary = panel.summarise(sample, [
        _seen(a, PanelStatus.REGISTERED, True), _seen(b, PanelStatus.NOT_REGISTERED),
        _seen(c, PanelStatus.REGISTERED, False), _seen(d, PanelStatus.UNKNOWN),
    ])
    assert (summary["n"], summary["unknown"], summary["share"]) == (4, 1, 0.6667)
    assert (summary["smp"]["elma"], summary["smp"]["other"]) == (1, 1)
    assert summary["by_size"]["50+"]["share"] == 1.0
    assert summary["by_size"]["5-9"]["share"] is None


def test_compare_counts_pairs_and_leaves_out_unknown() -> None:
    orgnrs = _orgnrs(6)
    yes, no, unknown = PanelStatus.REGISTERED, PanelStatus.NOT_REGISTERED, PanelStatus.UNKNOWN
    before = [no, yes, yes, no, unknown, yes]
    after = [yes, no, yes, no, yes, yes]
    result = panel.compare(
        [Company(o, "0") for o in orgnrs],
        [_seen(o, s, True if s == yes else None) for o, s in zip(orgnrs, before, strict=True)],
        [_seen(o, s, o != orgnrs[5] if s == yes else None)
         for o, s in zip(orgnrs, after, strict=True)],
    )
    assert (result["new"], result["lost"]) == (1, 1)
    assert (result["unchanged_registered"], result["unchanged_not_registered"]) == (2, 1)
    assert (result["pairs"], result["excluded_unknown"]) == (5, 1)
    assert (result["moved_from_elma"], result["moved_to_elma"]) == (1, 0)
    assert result["share_before"] == result["share_after"] == 0.6
    assert result["by_size"]["0"]["new"] == 1


def test_compare_refuses_another_sample() -> None:
    a, b = _orgnrs(2)
    seen_a, seen_b = _seen(a, PanelStatus.REGISTERED), _seen(b, PanelStatus.REGISTERED)
    with pytest.raises(PanelError):
        panel.compare([Company(a, "0")], [seen_a], [seen_b])


# --- the commands, end to end with a fake network ---------------------------


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> dict[str, SmlResult]:
    """Everything is registered on ELMA unless the test says otherwise."""
    answers: dict[str, SmlResult] = {}
    monkeypatch.setattr(panel, "resolve_smp", lambda o, **kw: answers.get(o, _yes(o)))
    monkeypatch.setattr(panel, "check_resolver", lambda resolver: None)
    monkeypatch.setattr(panel.time, "sleep", lambda seconds: None)
    return answers


@pytest.fixture
def drawn(tmp_path: Path) -> tuple[Path, list[str], list[str]]:
    """A drawn sample of 50 from 60 companies, plus controls for the round."""
    register = _register(tmp_path / "enheter.csv.gz", [_row(o) for o in _orgnrs(60)])
    folder = tmp_path / "ut"
    assert cli.main([
        "foer-etter", "trekk", "--register", str(register), "--registerdato", "2026-12-24",
        "--antall", "50", "--mappe", str(folder),
    ]) == 0
    controls = tmp_path / "status.csv"
    known = _orgnrs(10, start=91000000)
    controls.write_text(
        "orgnr;status\n" + "".join(f"{o};kan_motta\n" for o in known), encoding="utf-8"
    )
    base = ["--mappe", str(folder), "--kontroller", str(controls)]
    return folder, [c.orgnr for c in panel.read_sample(folder)], base


def test_before_after_flow(
    network: dict[str, SmlResult],
    drawn: tuple[Path, list[str], list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder, sample, base = drawn
    network |= {o: _no(o) for o in sample[:10]}
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    assert not (folder / "sammenligning.json").exists()
    before = (folder / "foer.csv").read_bytes()

    # Five companies register, one leaves, one moves to another SMP.
    network |= {o: _yes(o) for o in sample[:5]}
    network |= {sample[20]: _no(sample[20]), sample[30]: _yes(sample[30], OTHER)}
    assert cli.main(["foer-etter", "maal", "etter", *base]) == 0

    paired = json.loads((folder / "sammenligning.json").read_text(encoding="utf-8"))
    assert (paired["new"], paired["lost"], paired["pairs"]) == (5, 1, 50)
    assert (paired["share_before"], paired["share_after"], paired["change"]) == (0.8, 0.88, 0.08)
    assert paired["moved_from_elma"] == 1
    assert (folder / "foer.csv").read_bytes() == before
    assert "8,0 prosentpoeng" in capsys.readouterr().out


def test_before_is_never_overwritten(
    network: dict[str, SmlResult], drawn: tuple[Path, list[str], list[str]]
) -> None:
    folder, sample, base = drawn
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    before = (folder / "foer.csv").read_bytes()
    network |= {o: _no(o) for o in sample}
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 3
    assert (folder / "foer.csv").read_bytes() == before


def test_after_needs_before(
    network: dict[str, SmlResult], drawn: tuple[Path, list[str], list[str]]
) -> None:
    folder, _, base = drawn
    assert cli.main(["foer-etter", "maal", "etter", *base]) == 3
    assert not (folder / "etter.csv").exists()


def test_failed_controls_store_nothing(
    network: dict[str, SmlResult], drawn: tuple[Path, list[str], list[str]]
) -> None:
    """All lookups say NXDOMAIN: a broken network, not a mass deregistration."""
    folder, _, base = drawn
    network |= {o: _no(o) for o in _orgnrs(10, start=91000000)}
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 3
    assert not (folder / "foer.csv").exists()


def test_too_many_errors_store_nothing(
    network: dict[str, SmlResult], drawn: tuple[Path, list[str], list[str]]
) -> None:
    folder, sample, base = drawn
    network |= {o: _failed(o) for o in sample[:2]}
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 3
    assert not (folder / "foer.csv").exists()


def test_stability_counts_differences(
    network: dict[str, SmlResult], drawn: tuple[Path, list[str], list[str]]
) -> None:
    folder, sample, base = drawn
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    network[sample[0]] = _no(sample[0])
    summary = panel.run_stability("foer", folder, n=50)
    assert (summary["same"], summary["different"], summary["unknown"]) == (49, 1, 0)


# --- the stored data --------------------------------------------------------


def test_stored_sample_has_no_names_and_valid_numbers() -> None:
    header, *lines = (DATA / "utvalg.csv").read_text(encoding="utf-8").splitlines()
    assert header == "orgnr;ansatte_gruppe"
    assert len(lines) == panel.DEFAULT_SAMPLE_SIZE
    assert all(re.fullmatch(r"\d{9};(0|1-4|5-9|10-49|50\+)", line) for line in lines)
    orgnrs = [line[:9] for line in lines]
    assert orgnrs == sorted(set(orgnrs))
    assert all(is_valid(o) for o in orgnrs)


def test_stored_before_summary_matches_the_rows() -> None:
    stored = json.loads((DATA / "foer.json").read_text(encoding="utf-8"))
    counted = panel.summarise(
        panel.read_sample(DATA), panel.read_observations(DATA / "foer.csv")
    )
    assert counted == {key: stored[key] for key in counted}
