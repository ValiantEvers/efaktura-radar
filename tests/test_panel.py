"""Before/after panel. No network: every lookup is a fake.

The tests that matter most guard what cannot be repaired afterwards: an error
must never become "not registered", the sample must be repeatable, the "before"
files must never be overwritten, and a broken resolver must store nothing.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import itertools
import json
import os
import re
import threading
import time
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
#: The six files from 2026-12-24, one after the other.
BEFORE_SHA256 = "d27ee675a65af060bb427fd4dc4b31225a669cde16111b884058398d8215e51b"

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


def test_exits_get_one_reason_each_and_match_the_frame(tmp_path: Path) -> None:
    kept, both, bankrupt, winding, forced, vat, form, deleted, outsider = _orgnrs(9)
    path = _register(tmp_path / "enheter.csv.gz", [
        _row(kept),
        # Most bankrupt companies leave the VAT register too. Counted as bankrupt.
        _row(both, konkurs="true", underAvvikling="true", registrertIMvaRegisteret="false"),
        _row(bankrupt, konkurs="true"),
        _row(winding, underAvvikling="true"),
        _row(forced, underTvangsavviklingEllerTvangsopplosning="true"),
        _row(vat, registrertIMvaRegisteret="false"),
        _row(form, **{"organisasjonsform.kode": "ASA"}),
        _row(outsider, konkurs="true"),
    ])
    sample = [
        Company(o, "0") for o in (kept, both, bankrupt, winding, forced, vat, form, deleted)
    ]
    rows, exits = panel.read_exits(path, sample)
    assert rows == 8
    assert exits == {
        both: "konkurs", bankrupt: "konkurs", winding: "under_avvikling",
        forced: "under_tvangsopplosning", vat: "ute_av_mva", form: "annen_form",
        deleted: "slettet",
    }
    assert set(exits.values()) == set(panel.EXIT_REASONS)
    still = {c.orgnr for c in panel.read_frame(path).companies}
    assert {c.orgnr for c in sample} - exits.keys() == still


def test_a_company_listed_twice_stops_the_exit_count(tmp_path: Path) -> None:
    (a,) = _orgnrs(1)
    path = _register(tmp_path / "enheter.csv.gz", [_row(a), _row(a, konkurs="true")])
    with pytest.raises(PanelError, match="flere ganger"):
        panel.read_exits(path, [Company(a, "0")])


def test_half_a_download_is_not_read_as_deleted_companies(tmp_path: Path) -> None:
    orgnrs = _orgnrs(2000)
    whole = _register(tmp_path / "enheter.csv.gz", [_row(o) for o in orgnrs]).read_bytes()
    half = tmp_path / "halv.csv.gz"
    half.write_bytes(whole[: len(whole) // 2])
    with pytest.raises(PanelError, match="hele registerfila"):
        panel.read_exits(half, [Company(o, "0") for o in orgnrs])
    with pytest.raises(PanelError, match="hele registerfila"):
        panel.read_frame(half)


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


def test_a_dead_resolver_stops_the_round_early() -> None:
    calls: list[str] = []

    def dead(orgnr: str) -> SmlResult:
        calls.append(orgnr)
        time.sleep(0.002)  # slower than the thread that counts the errors
        return _failed(orgnr)

    with pytest.raises(PanelError, match="LifetimeTimeout"):
        panel.measure(_orgnrs(3000), dead, workers=4, attempts=2, pause=0, max_unknown=20)
    assert len(calls) < 1000


def test_waiting_retries_end_when_the_round_is_discarded() -> None:
    first, second = _orgnrs(2)
    waiting = threading.Event()

    def lookup(orgnr: str) -> SmlResult:
        if orgnr == second:
            waiting.set()
            return _failed(orgnr)
        waiting.wait(5)
        raise RuntimeError("broken")

    # With an hour between the attempts, this only ends if the wait is broken off.
    with pytest.raises(RuntimeError, match="broken"):
        panel.measure([first, second], lookup, workers=2, attempts=2, pause=3600)


def test_exactly_the_allowed_number_of_errors_is_accepted() -> None:
    orgnrs = _orgnrs(50)
    found = panel.measure(
        orgnrs, lambda o: _failed(o) if o in orgnrs[:3] else _yes(o),
        workers=5, attempts=1, max_unknown=3,
    )
    assert sum(o.status == PanelStatus.UNKNOWN for o in found) == 3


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
    monkeypatch.setattr(panel, "RETRY_PAUSE", 0.0)
    return answers


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Set the time of day. All rounds happen on 2027-01-27, UTC."""

    def set_time(hhmmss: str) -> None:
        monkeypatch.setattr(panel, "_now", lambda: f"2027-01-27T{hhmmss}+00:00")

    return set_time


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


def test_newly_registered_control_is_reported_but_does_not_stop(
    network: dict[str, SmlResult],
    drawn: tuple[Path, list[str], list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder, _, base = drawn
    joined, outside = _orgnrs(2, start=92000000)
    with (folder.parent / "status.csv").open("a", encoding="utf-8") as handle:
        handle.write(f"{joined};ikke_registrert\n{outside};ikke_registrert\n")
    network[outside] = _no(outside)
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    controls = json.loads((folder / "foer.json").read_text(encoding="utf-8"))["controls"]
    assert controls == {
        "known_registered": 10, "known_registered_confirmed": 10,
        "known_not_registered": 2, "known_not_registered_confirmed": 1,
        "newly_registered": 1, "unknown": 0,
    }
    out = capsys.readouterr().out
    assert "10 av 10 registrerte og 1 av 2 uregistrerte" in out
    assert "Merk: 1 av kontrollene" in out


@pytest.mark.parametrize("content", [
    "orgnr;status\n910000004;feil\n",  # not an answer, so it cannot be a control
    "orgnr;status\n910000004;ikke_registrert\n",  # nothing that must be found
    "orgnr;navn\n910000004;kan_motta\n",
])
def test_unusable_controls_stop_before_any_lookup(
    monkeypatch: pytest.MonkeyPatch, drawn: tuple[Path, list[str], list[str]], content: str
) -> None:
    folder, _, base = drawn
    (folder.parent / "status.csv").write_text(content, encoding="utf-8")
    monkeypatch.setattr(panel, "check_resolver", lambda resolver: pytest.fail("asked DNS"))
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 3


@pytest.mark.parametrize(
    ("old", "new"),
    [(";registrert;", ";Registrert;"), (";registrert;", ";;"), (";1;2026", ";ja;2026")],
)
def test_corrupt_before_file_is_rejected_before_any_lookup(
    network: dict[str, SmlResult],
    drawn: tuple[Path, list[str], list[str]],
    monkeypatch: pytest.MonkeyPatch,
    clock: Callable[[str], None],
    old: str,
    new: str,
) -> None:
    """An unknown status used to be counted as "not registered"."""
    clock("12:00:00")
    folder, _, base = drawn
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    path = folder / "foer.csv"
    text = path.read_text(encoding="utf-8").replace("2027", "2026")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    monkeypatch.setattr(panel, "check_resolver", lambda resolver: pytest.fail("asked DNS"))
    assert cli.main(["foer-etter", "maal", "etter", *base]) == 3
    assert not (folder / "etter.csv").exists()


def test_stability_counts_differences(
    network: dict[str, SmlResult],
    drawn: tuple[Path, list[str], list[str]],
    clock: Callable[[str], None],
) -> None:
    folder, sample, base = drawn
    clock("12:00:00")
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    network[sample[0]] = _no(sample[0])
    clock("12:10:00")
    summary = panel.run_stability("foer", folder, n=50)
    assert (summary["same"], summary["different"], summary["unknown"]) == (49, 1, 0)


def test_stability_too_early_stores_nothing(
    network: dict[str, SmlResult],
    drawn: tuple[Path, list[str], list[str]],
    clock: Callable[[str], None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder, _, base = drawn
    stability = ["foer-etter", "stabilitet", "foer", "--antall", "50", "--mappe", str(folder)]
    assert cli.main(stability) == 3  # no round yet
    clock("12:00:00")
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    clock("12:09:59")
    assert cli.main(stability) == 3
    assert "Vent til" in capsys.readouterr().err
    assert not list(folder.glob("*stabilitet*"))
    clock("12:10:00")
    assert cli.main(stability) == 0


def test_stability_checks_the_resolver_again_afterwards(
    network: dict[str, SmlResult],
    drawn: tuple[Path, list[str], list[str]],
    clock: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder, _, base = drawn
    clock("12:00:00")
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    clock("12:30:00")
    answers = iter([None, PanelError("Navnetjeneren svarer på navn som ikke finnes")])

    def turns_bad(resolver: object) -> None:
        if (problem := next(answers)) is not None:
            raise problem

    monkeypatch.setattr(panel, "check_resolver", turns_bad)
    with pytest.raises(PanelError, match="ikke finnes"):
        panel.run_stability("foer", folder, n=50)
    assert not list(folder.glob("*stabilitet*"))


def test_stability_of_more_than_the_sample_is_refused(
    network: dict[str, SmlResult], drawn: tuple[Path, list[str], list[str]]
) -> None:
    folder, _, base = drawn
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    with pytest.raises(PanelError, match="51 av 50"):
        panel.run_stability("foer", folder, n=51)


# --- files are complete or absent -------------------------------------------


def test_failed_write_leaves_no_files(tmp_path: Path) -> None:
    with pytest.raises(PanelError, match="ingenting er lagret"):
        panel._store({tmp_path / "a.csv": "a", tmp_path / "missing" / "b.json": "b"})
    assert list(tmp_path.iterdir()) == []


def test_store_never_replaces_a_file_and_leaves_no_temporary_ones(tmp_path: Path) -> None:
    (tmp_path / "b.json").write_text("before", encoding="utf-8")
    with pytest.raises(PanelError, match=r"ikke overskrevet$"):  # and no temporary names
        panel._store({tmp_path / "a.csv": "a", tmp_path / "b.json": "b"})
    assert [p.name for p in tmp_path.iterdir()] == ["b.json"]
    assert (tmp_path / "b.json").read_text(encoding="utf-8") == "before"


def test_finished_measurement_survives_a_failed_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answers are kept under the temporary name that the message gives."""

    def locked(source: Path, target: Path) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(panel.os, "link", locked)
    with pytest.raises(PanelError, match=r"a\.csv\.\d+\.tmp"):
        panel._store({tmp_path / "a.csv": "a;b\n", tmp_path / "a.json": "{}\n"})
    assert sorted(p.read_bytes() for p in tmp_path.iterdir()) == [b"a;b\n", b"{}\n"]


def _break_link(monkeypatch: pytest.MonkeyPatch, number: int, exc: BaseException) -> None:
    """The given link fails, counted from now. The ones before it are real."""
    real, count = os.link, itertools.count(1)

    def link(source: Path, target: Path) -> None:
        if next(count) == number:
            raise exc
        real(source, target)

    monkeypatch.setattr(panel.os, "link", link)


def test_failed_rename_names_every_file_that_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _break_link(monkeypatch, 2, PermissionError("locked"))
    with pytest.raises(PanelError) as stopped:
        panel._store({tmp_path / name: name for name in ("a.csv", "b.json", "a.json")})
    told = re.findall(r"([^\\/ ]+\.\d+\.tmp) skal hete ([^, ]+)", str(stopped.value))
    assert [name for _, name in told] == ["b.json", "a.json"]
    assert {p.name for p in tmp_path.iterdir()} == {"a.csv", *(tmp for tmp, _ in told)}


def test_a_round_cut_off_between_two_names_can_be_completed(
    network: dict[str, SmlResult],
    drawn: tuple[Path, list[str], list[str]],
    clock: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The December round cannot be repeated, so the answers must be found again."""
    folder, _, base = drawn
    clock("12:00:00")
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    # Left by an earlier run that was cut off while writing. Must not be used.
    half = folder / "etter.json.1.tmp"
    half.write_text("{", encoding="utf-8")
    os.utime(half, (0, 0))
    with monkeypatch.context() as broken:
        _break_link(broken, 2, KeyboardInterrupt())
        with pytest.raises(KeyboardInterrupt):
            cli.main(["foer-etter", "maal", "etter", *base])
    assert not (folder / "etter.json").exists()

    clock("12:30:00")
    stability = ["foer-etter", "stabilitet", "etter", "--antall", "50", "--mappe", str(folder)]
    messages = []
    for command in (["foer-etter", "maal", "etter", *base], stability):
        capsys.readouterr()
        assert cli.main(command) == 3
        messages.append(capsys.readouterr().err)
    assert _exits(folder, folder.parent / "enheter.csv.gz") == 3
    messages.append(capsys.readouterr().err)
    for message in messages:
        assert "Lagringen ble avbrutt" in message
        told = re.findall(r"([^\\/ ]+\.\d+\.tmp) skal hete ([^,\s]+)", message)
        assert [name for _, name in told] == ["sammenligning.json", "etter.json"]
        assert half.name not in message

    for temporary, name in told:
        (folder / temporary).rename(folder / name)
    assert cli.main(stability) == 0
    assert cli.main(["foer-etter", "maal", "etter", *base]) == 3
    assert "avbrutt" not in capsys.readouterr().err


# --- companies that disappear -----------------------------------------------


@pytest.fixture
def measured(
    network: dict[str, SmlResult],
    drawn: tuple[Path, list[str], list[str]],
    clock: Callable[[str], None],
) -> tuple[Path, list[str], list[str]]:
    """Both rounds are done: 40 of 50 before, then 3 left and 2 joined."""
    folder, sample, base = drawn
    clock("12:00:00")
    network |= {o: _no(o) for o in sample[:10]}
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    network |= {o: _yes(o) for o in sample[:2]} | {o: _no(o) for o in sample[10:13]}
    assert cli.main(["foer-etter", "maal", "etter", *base]) == 0
    return folder, sample, base


def _exits(folder: Path, register: Path, day: str = "2027-01-27", *extra: str) -> int:
    return cli.main([
        "foer-etter", "frafall", "--register", str(register), "--registerdato", day,
        "--mappe", str(folder), *extra,
    ])


def test_exits_give_the_second_figure_by_hand(
    measured: tuple[Path, list[str], list[str]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder, sample, _ = measured
    # Two of the three that left Peppol are gone, and so are two others:
    # one that never was in Peppol and one that still is.
    changes = {
        sample[10]: {"konkurs": "true", "registrertIMvaRegisteret": "false"},
        sample[9]: {"registrertIMvaRegisteret": "false"},
        sample[49]: {"underAvvikling": "true"},
    }
    january = _register(tmp_path / "januar.csv.gz", [
        _row(o, **changes.get(o, {})) for o in _orgnrs(60) if o != sample[11]
    ])
    stored = {p.name: p.read_bytes() for p in folder.iterdir()}
    capsys.readouterr()
    assert _exits(folder, january) == 0
    out = capsys.readouterr().out

    text = (folder / "frafall.json").read_text(encoding="utf-8")
    result = json.loads(text)
    drawn_all, still = result["all_drawn"], result["still_qualify"]
    assert (drawn_all["before"]["registered"], drawn_all["after"]["registered"]) == (40, 39)
    assert drawn_all["after"]["n"] == 50
    # 46 left. Before: 40 - 3 gone. After: 39 - 1 gone.
    assert (still["before"]["registered"], still["after"]["registered"]) == (37, 38)
    assert (still["after"]["n"], still["after"]["share"]) == (46, 0.8261)
    assert (still["paired"]["new"], still["paired"]["lost"]) == (2, 1)
    assert result["no_longer_qualify"] == {"n": 4, "reasons": {
        "slettet": 1, "konkurs": 1, "under_avvikling": 1, "under_tvangsopplosning": 0,
        "ute_av_mva": 1, "annen_form": 0,
    }}
    assert (result["deregistered"]["n"], result["deregistered"]["no_longer_qualify"]) == (3, 2)
    assert result["deregistered"]["reasons"]["slettet"] == 1
    assert result["deregistered"]["reasons"]["konkurs"] == 1

    # The main figure is the one the round itself stored.
    paired = json.loads((folder / "sammenligning.json").read_text(encoding="utf-8"))
    assert drawn_all["paired"] == {key: paired[key] for key in drawn_all["paired"]}
    # Counts only, and nothing else in the folder has changed.
    assert not re.search(r"\d{9}", text.replace(result["source_sha256"], ""))
    assert {p.name: p.read_bytes() for p in folder.iterdir() if p.name in stored} == stored

    assert "Alle som ble trukket: 80,0 % før, 78,0 % etter" in out
    assert "Fortsatt i populasjonen: 80,4 % før, 82,6 % etter" in out
    assert "Avregistrert fra Peppol: 3. Av dem er 2 ute av populasjonen" in out
    assert "(slettet 1, konkurs 1)" in out
    assert "Merk" not in out

    assert _exits(folder, january) == 3  # never overwritten
    assert (folder / "frafall.json").read_text(encoding="utf-8") == text


def test_a_register_file_from_another_day_must_be_intended(
    measured: tuple[Path, list[str], list[str]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder, _, _ = measured
    january = _register(tmp_path / "januar.csv.gz", [_row(o) for o in _orgnrs(60)[1:]])
    assert _exits(folder, january, "2027-01-26") == 3
    assert "--annen-dag" in capsys.readouterr().err
    # No file is from the future, whatever the flag says.
    assert _exits(folder, january, "2027-01-28", "--annen-dag") == 3
    assert "i dag er 2027-01-27" in capsys.readouterr().err
    assert not (folder / "frafall.json").exists()

    assert _exits(folder, january, "2027-01-26", "--annen-dag") == 0
    assert "2027-01-26, 1 dag før målingen" in capsys.readouterr().out
    result = json.loads((folder / "frafall.json").read_text(encoding="utf-8"))
    assert result["days_from_measurement"] == -1


@pytest.mark.parametrize(
    ("rows", "day", "message"),
    [
        (60, "2027-01-27", "trukket fra"),  # the file the sample was drawn from
        (59, "2026-12-24", "nyere"),
        (59, "27.01.2027", "ÅÅÅÅ-MM-DD"),
        (59, "ÅÅÅÅ-MM-DD", "ÅÅÅÅ-MM-DD"),  # the command in CLAUDE.md, pasted as it stands
        (50, "2027-01-27", "ikke hel"),
    ],
)
def test_wrong_register_file_is_refused(
    measured: tuple[Path, list[str], list[str]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    rows: int,
    day: str,
    message: str,
) -> None:
    folder, _, _ = measured
    register = tmp_path / "enheter.csv.gz"
    if rows < 60:
        register = _register(tmp_path / "ny.csv.gz", [_row(o) for o in _orgnrs(rows)])
    assert _exits(folder, register, day) == 3
    assert message in capsys.readouterr().err
    assert not (folder / "frafall.json").exists()


def test_exits_need_the_after_round(
    network: dict[str, SmlResult], drawn: tuple[Path, list[str], list[str]], tmp_path: Path
) -> None:
    folder, _, base = drawn
    assert cli.main(["foer-etter", "maal", "foer", *base]) == 0
    assert _exits(folder, tmp_path / "enheter.csv.gz") == 3


def test_a_tiny_fall_is_not_printed_as_minus_zero() -> None:
    assert [cli._percent(x) for x in (-0.0004, -0.012, 0.7922)] == ["0,0", "-1,2", "79,2"]


# --- the stored data --------------------------------------------------------


def test_stored_sample_has_no_names_and_valid_numbers() -> None:
    header, *lines = (DATA / "utvalg.csv").read_text(encoding="utf-8").splitlines()
    assert header == "orgnr;ansatte_gruppe"
    assert len(lines) == panel.DEFAULT_SAMPLE_SIZE
    assert all(re.fullmatch(r"\d{9};(0|1-4|5-9|10-49|50\+)", line) for line in lines)
    orgnrs = [line[:9] for line in lines]
    assert orgnrs == sorted(set(orgnrs))
    assert all(is_valid(o) for o in orgnrs)


def _stored_rounds() -> list[Path]:
    """Includes the control and the January round as soon as they are committed."""
    return sorted(
        path for path in DATA.parent.glob("foer-og-etter*/*.csv")
        if path.name in ("foer.csv", "etter.csv")
    )


@pytest.mark.parametrize("path", _stored_rounds(), ids=lambda p: f"{p.parent.name}/{p.name}")
def test_stored_summary_matches_the_rows(path: Path) -> None:
    folder = path.parent
    sample, observations = panel.read_sample(folder), panel.read_observations(path)
    stored = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    counted = panel.summarise(sample, observations)
    assert counted == {key: stored[key] for key in counted}
    assert panel._observations_text(observations).encode() == path.read_bytes()
    if path.name == "etter.csv":
        stored = json.loads((folder / "sammenligning.json").read_text(encoding="utf-8"))
        compared = panel.compare(
            sample, panel.read_observations(folder / "foer.csv"), observations
        )
        assert compared == {key: stored[key] for key in compared}


@pytest.mark.parametrize(
    "folder", sorted(DATA.parent.glob("foer-og-etter*")), ids=lambda folder: folder.name
)
def test_the_before_picture_is_unchanged(folder: Path) -> None:
    """It cannot be taken again. The control folder must hold the same copy."""
    locked = ("utvalg.csv", "utvalg.json", "foer.csv", "foer.json",
              "foer-stabilitet.csv", "foer-stabilitet.json")
    digest = hashlib.sha256()
    for name in locked:
        digest.update((folder / name).read_bytes())
    assert digest.hexdigest() == BEFORE_SHA256
