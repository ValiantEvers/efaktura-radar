"""Before/after panel: how many VAT-registered limited companies are in Peppol?

One fixed random sample is looked up twice, before and after the duty to send
e-invoices starts on 2027-01-01. The same companies are compared pairwise, so
the change is not blurred by drawing two different samples.

    register file -> frame -> sample -> DNS (SML) -> per-company result -> summary
    new register file + both rounds -> who still qualifies -> second figure

Rules that keep the numbers honest:

* **DNS only.** "Registered" means that the SML has a NAPTR record. It does not
  prove that the company accepts *invoices*; that would need the SMP.
* **An error is never a "no".** Only a real NXDOMAIN counts as not registered.
  Timeouts and SERVFAIL are retried, then stored as unknown and left out of the
  share.
* **A result is never overwritten.** The "before" picture cannot be taken again
  after New Year, so existing files make the command stop.
* **A broken resolver writes nothing.** Controls with a known answer run first
  and last. This is the same idea as the safety valve in :mod:`.store`.
* **A file appears complete or not at all.** All files of a round are finished
  under temporary names first. If the program is cut off while they get their
  real names, no answers are lost, and the next command says what to rename.

Stored per company: the organisation number, a size group and the DNS answer. No
names, addresses, e-mail or phone numbers.
"""

from __future__ import annotations

import base64
import concurrent.futures as futures
import csv
import gzip
import hashlib
import itertools
import json
import math
import operator
import os
import random
import secrets
import threading
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import dns.exception
import dns.resolver

from .check import Status
from .orgnr import is_valid
from .sml import SCHEME, ZONE_PROD, SmlResult, resolve_smp

__all__ = [
    "DEFAULT_DIR",
    "DEFAULT_SAMPLE_SIZE",
    "DEFAULT_SEED",
    "EXIT_REASONS",
    "MAIN_NAMESERVERS",
    "SECOND_NAMESERVERS",
    "SIZE_GROUPS",
    "Company",
    "Frame",
    "Observation",
    "PanelError",
    "PanelStatus",
    "check_controls",
    "check_resolver",
    "compare",
    "draw_sample",
    "make_resolver",
    "measure",
    "paired_change",
    "read_exits",
    "read_frame",
    "run_draw",
    "run_exits",
    "run_round",
    "run_stability",
    "size_group",
    "summarise",
    "wilson",
]

DEFAULT_DIR = Path("data/foer-og-etter")
DEFAULT_SAMPLE_SIZE = 5000
#: Written down so that the draw can be repeated from the same register file.
DEFAULT_SEED = 20261224

#: Fixed public resolvers, so that both rounds ask in the same way no matter
#: which machine or network they run on.
MAIN_NAMESERVERS = ("8.8.8.8", "8.8.4.4")
SECOND_NAMESERVERS = ("1.1.1.1", "1.0.0.1")

MAX_WORKERS = 40
#: DFØ: registered on ELMA. The radar workflow uses the same control.
KNOWN_REGISTERED = "986252932"
#: A round is discarded if more than this share of the lookups ends as unknown.
MAX_UNKNOWN_SHARE = 0.02
#: A round is discarded if fewer than this share of the controls that the radar
#: last saw as registered are found. Matches the 10 % valve in the radar itself.
MIN_CONTROL_SHARE = 0.90
#: Seconds before the first retry. Doubles for each new attempt.
RETRY_PAUSE = 1.0
#: The stability run is a second look later on, not the same moment twice.
MIN_STABILITY_WAIT = timedelta(minutes=10)
#: A new register file with fewer rows than this share of the first is not whole.
MIN_REGISTER_SHARE = 0.95

#: Why a company no longer belongs to the population, with the text for people.
#: A company is counted once, under the first reason that fits. The order was
#: decided before the January file existed. It matters because most companies
#: that go bankrupt or are wound up also leave the VAT register.
EXIT_REASONS = {
    "slettet": "slettet",
    "konkurs": "konkurs",
    "under_avvikling": "under avvikling",
    "under_tvangsopplosning": "under tvangsavvikling eller tvangsoppløsning",
    "ute_av_mva": "ute av Merverdiavgiftsregisteret",
    "annen_form": "ikke lenger aksjeselskap",
}

SIZE_GROUPS = ("0", "1-4", "5-9", "10-49", "50+")

#: Two-sided 95 % quantile of the standard normal distribution.
_Z95 = 1.959963984540054

_REQUIRED_COLUMNS = (
    "organisasjonsnummer",
    "organisasjonsform.kode",
    "registrertIMvaRegisteret",
    "konkurs",
    "underAvvikling",
    "underTvangsavviklingEllerTvangsopplosning",
    "antallAnsatte",
    "harRegistrertAntallAnsatte",
)
_SAMPLE_FIELDS = ("orgnr", "ansatte_gruppe")
_RESULT_FIELDS = (
    "orgnr", "status", "smp_host", "on_elma", "checked_at", "attempts", "error",
)
_CONTROL_FIELDS = ("orgnr", "status")

Lookup = Callable[[str], SmlResult]


class PanelError(RuntimeError):
    """The round cannot be trusted, or a file would be overwritten."""


class PanelStatus:
    """Outcomes. Plain strings, because they go straight into the CSV."""

    REGISTERED = "registrert"
    NOT_REGISTERED = "ikke_registrert"
    UNKNOWN = "ukjent"


_PANEL_STATUSES = frozenset(
    {PanelStatus.REGISTERED, PanelStatus.NOT_REGISTERED, PanelStatus.UNKNOWN}
)
#: The radar's statuses that say whether the company was in Peppol.
_CONTROL_STATUSES = frozenset(
    {Status.CAN_RECEIVE, Status.REGISTERED_NO_INVOICE, Status.NOT_REGISTERED}
)


@dataclass(frozen=True, slots=True)
class Company:
    orgnr: str
    size: str


@dataclass(frozen=True, slots=True)
class Frame:
    """The population the sample is drawn from, sorted by organisation number."""

    companies: tuple[Company, ...]
    rows_in_file: int
    #: AS in the VAT register, before inactive companies are removed.
    vat_registered_as: int

    @property
    def digest(self) -> str:
        """Fingerprint of the sorted organisation numbers."""
        joined = "\n".join(c.orgnr for c in self.companies)
        return hashlib.sha256(joined.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class Observation:
    orgnr: str
    status: str
    smp_host: str
    on_elma: bool | None
    checked_at: str
    attempts: int
    error: str


# --- population and sample --------------------------------------------------


def size_group(employees: str, has_registered_employees: str) -> str:
    """Map the register's employee fields to a size group.

    Brønnøysund hides the number for 1-4 employees: ``antallAnsatte`` is blank
    while ``harRegistrertAntallAnsatte`` is true. Blank plus false means that no
    employees are registered.
    """
    if not employees:
        return "1-4" if has_registered_employees == "true" else "0"
    count = int(employees)
    if count == 0:
        return "0"
    if count < 5:
        return "1-4"
    if count < 10:
        return "5-9"
    return "10-49" if count < 50 else "50+"


def _register_rows(path: Path) -> Iterator[tuple[str, ...]]:
    """The needed columns of the full open register, in ``_REQUIRED_COLUMNS`` order."""
    try:
        with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle)
            header = next(reader, [])
            missing = [name for name in _REQUIRED_COLUMNS if name not in header]
            if missing:
                raise PanelError(f"Registerfila mangler kolonner: {', '.join(missing)}")
            yield from map(
                operator.itemgetter(*(header.index(name) for name in _REQUIRED_COLUMNS)),
                reader,
            )
    except (OSError, EOFError, zlib.error, UnicodeDecodeError, csv.Error, IndexError) as exc:
        raise PanelError(f"Kan ikke lese hele registerfila {path}: {exc}") from exc


def _exit_reason(form: str, vat: str, bankrupt: str, winding_up: str, forced: str) -> str:
    """The first requirement the company fails, or "" if it belongs to the population."""
    if bankrupt != "false":
        return "konkurs"
    if winding_up != "false":
        return "under_avvikling"
    if forced != "false":
        return "under_tvangsopplosning"
    if vat != "true":
        return "ute_av_mva"
    return "annen_form" if form != "AS" else ""


def read_frame(path: Path) -> Frame:
    """Read the full open register (gzip CSV) and keep the population.

    Kept: limited companies (AS) in the VAT register that are not bankrupt, not
    being wound up and not being dissolved.
    """
    companies: list[Company] = []
    rows = 0
    vat_registered = 0
    for orgnr, form, vat, *flags, employees, has_employees in _register_rows(path):
        rows += 1
        vat_registered += form == "AS" and vat == "true"
        if _exit_reason(form, vat, *flags):
            continue
        if not is_valid(orgnr):
            raise PanelError(f"Ugyldig organisasjonsnummer i registerfila: {orgnr!r}")
        companies.append(Company(orgnr, size_group(employees, has_employees)))
    companies.sort(key=lambda c: c.orgnr)
    if len({c.orgnr for c in companies}) != len(companies):
        raise PanelError("Registerfila har samme organisasjonsnummer flere ganger")
    return Frame(tuple(companies), rows, vat_registered)


def read_exits(path: Path, sample: Iterable[Company]) -> tuple[int, dict[str, str]]:
    """Which sampled companies have left the population, and why.

    Returns the number of rows in the register file and a map from organisation
    number to a key in ``EXIT_REASONS``. The open file has no deleted companies,
    so a company that is not there has been deleted.
    """
    sampled = {c.orgnr for c in sample}
    seen: set[str] = set()
    exits: dict[str, str] = {}
    rows = 0
    for orgnr, form, vat, bankrupt, winding_up, forced, *_ in _register_rows(path):
        rows += 1
        if orgnr not in sampled:
            continue
        if orgnr in seen:
            raise PanelError("Registerfila har samme organisasjonsnummer flere ganger")
        seen.add(orgnr)
        reason = _exit_reason(form, vat, bankrupt, winding_up, forced)
        if reason:
            exits[orgnr] = reason
    return rows, exits | dict.fromkeys(sampled - seen, "slettet")


def draw_sample(companies: Sequence[Company], n: int, seed: int) -> list[Company]:
    """Simple random sample without replacement, returned in sorted order.

    The input must be sorted by organisation number, otherwise the same seed
    would give another sample.
    """
    if any(a.orgnr >= b.orgnr for a, b in itertools.pairwise(companies)):
        raise ValueError("companies must be sorted by orgnr without duplicates")
    picked = random.Random(seed).sample(range(len(companies)), n)
    return [companies[i] for i in sorted(picked)]


# --- lookups ----------------------------------------------------------------


def make_resolver(nameservers: Sequence[str]) -> dns.resolver.Resolver:
    """A resolver that ignores the machine's own DNS settings."""
    resolver = dns.resolver.Resolver(configure=False)
    resolver.nameservers = list(nameservers)
    return resolver


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _observe(
    orgnr: str, lookup: Lookup, attempts: int, pause: float, stop: threading.Event
) -> Observation:
    result = lookup(orgnr)
    used = 1
    while result.error is not None and used < attempts:
        if stop.wait(pause * 2 ** (used - 1)):
            break  # the whole round is being discarded
        result = lookup(orgnr)
        used += 1
    if result.error is not None:
        return Observation(orgnr, PanelStatus.UNKNOWN, "", None, _now(), used, result.error)
    if not result.registered:
        return Observation(orgnr, PanelStatus.NOT_REGISTERED, "", None, _now(), used, "")
    if result.smp_url is None:
        # Registered, but the record could not be read. Do not guess the SMP.
        return Observation(orgnr, PanelStatus.REGISTERED, "", None, _now(), used, "")
    host = urlsplit(result.smp_url).hostname or ""
    return Observation(
        orgnr, PanelStatus.REGISTERED, host, result.on_elma, _now(), used, ""
    )


def measure(
    orgnrs: Iterable[str],
    lookup: Lookup,
    *,
    workers: int = 30,
    attempts: int = 4,
    pause: float | None = None,
    max_unknown: float = math.inf,
) -> list[Observation]:
    """Look up every company, retry errors, and return the results sorted.

    Stops as soon as more than ``max_unknown`` lookups have failed for good. A
    dead resolver would otherwise be asked for more than an hour before the
    round is discarded anyway.
    """
    if not 1 <= workers <= MAX_WORKERS:
        raise ValueError(f"workers must be between 1 and {MAX_WORKERS}")
    wait = RETRY_PAUSE if pause is None else pause
    stop = threading.Event()
    found: list[Observation] = []
    unknown = 0
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(_observe, o, lookup, attempts, wait, stop) for o in orgnrs]
        try:
            for job in futures.as_completed(jobs):
                found.append(job.result())
                unknown += found[-1].status == PanelStatus.UNKNOWN
                if unknown > max_unknown:
                    raise PanelError(
                        f"{unknown} oppslag feilet etter {len(found)} av {len(jobs)} "
                        f"(sist: {found[-1].error}). Ingenting er lagret, prøv igjen"
                    )
        except BaseException:
            stop.set()
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return sorted(found, key=lambda o: o.orgnr)


def check_resolver(resolver: dns.resolver.Resolver, *, probes: int = 5) -> None:
    """Stop unless the resolver finds a known company and gives real NXDOMAIN.

    Some networks answer every unknown name with an address of their own. That
    would turn every unregistered company into something else than a "no".
    """
    known = resolve_smp(KNOWN_REGISTERED, resolver=resolver)
    if not (known.registered and known.on_elma):
        raise PanelError(f"Kontrollen {KNOWN_REGISTERED} ble ikke funnet: {known.error}")
    for _ in range(probes):
        label = base64.b32encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
        try:
            resolver.resolve(f"{label}.{SCHEME}.{ZONE_PROD}", "NAPTR", lifetime=10.0)
        except dns.resolver.NXDOMAIN:
            continue
        except dns.exception.DNSException as exc:
            raise PanelError(f"Ventet NXDOMAIN, fikk {type(exc).__name__}") from exc
        raise PanelError("Navnetjeneren svarer på navn som ikke finnes")


def check_controls(
    known: Mapping[str, str], observed: Iterable[Observation]
) -> dict[str, int]:
    """Compare lookups with the status the weekly radar stored last.

    ``known`` maps organisation number to the radar's status. Any status other
    than ``ikke_registrert`` means that the company was in Peppol.

    ``newly_registered`` is reported, but is no reason to stop: a company may
    have joined since the radar last looked. A resolver that invents answers is
    caught by the made-up names in :func:`check_resolver`.
    """
    tally = Counter[str]()
    for obs in observed:
        was_registered = known[obs.orgnr] != Status.NOT_REGISTERED
        side = "registered" if was_registered else "not_registered"
        tally[f"known_{side}"] += 1
        expected = PanelStatus.REGISTERED if was_registered else PanelStatus.NOT_REGISTERED
        if obs.status == expected:
            tally[f"known_{side}_confirmed"] += 1
        elif obs.status == PanelStatus.UNKNOWN:
            tally["unknown"] += 1
        elif not was_registered:
            tally["newly_registered"] += 1
    return {
        key: tally[key]
        for key in (
            "known_registered",
            "known_registered_confirmed",
            "known_not_registered",
            "known_not_registered_confirmed",
            "newly_registered",
            "unknown",
        )
    }


# --- statistics -------------------------------------------------------------


def wilson(hits: int, n: int) -> tuple[float, float]:
    """95 % Wilson interval for a share. No finite population correction."""
    if n == 0:
        return (0.0, 1.0)
    share = hits / n
    z2 = _Z95**2
    centre = (share + z2 / (2 * n)) / (1 + z2 / n)
    half = _Z95 * math.sqrt(share * (1 - share) / n + z2 / (4 * n * n)) / (1 + z2 / n)
    return (max(0.0, centre - half), min(1.0, centre + half))


def paired_change(new: int, lost: int, n: int) -> tuple[float, float, float]:
    """Change in share for the same companies, with a 95 % interval.

    Adjusted Wald interval for paired proportions (Bonett and Price, 2012). It
    stays sensible when nothing, or almost nothing, has changed.
    """
    if n == 0:
        raise ValueError("no pairs to compare")
    gain = (new + 1) / (n + 2)
    loss = (lost + 1) / (n + 2)
    half = _Z95 * math.sqrt((gain + loss - (gain - loss) ** 2) / (n + 2))
    centre = gain - loss
    return ((new - lost) / n, max(-1.0, centre - half), min(1.0, centre + half))


def _share(hits: int, n: int) -> dict[str, Any]:
    low, high = wilson(hits, n)
    return {
        "share": round(hits / n, 4) if n else None,
        "ci95": [round(low, 4), round(high, 4)] if n else None,
    }


def _count(observations: Iterable[Observation]) -> dict[str, Any]:
    tally = Counter(o.status for o in observations)
    registered = tally[PanelStatus.REGISTERED]
    known = registered + tally[PanelStatus.NOT_REGISTERED]
    return {
        "n": known + tally[PanelStatus.UNKNOWN],
        "registered": registered,
        "not_registered": tally[PanelStatus.NOT_REGISTERED],
        "unknown": tally[PanelStatus.UNKNOWN],
        **_share(registered, known),
    }


def summarise(
    sample: Sequence[Company], observations: Sequence[Observation]
) -> dict[str, Any]:
    """Counts and shares. Unknown results are counted, but not in the share."""
    size_of = {c.orgnr: c.size for c in sample}
    if sorted(size_of) != sorted(o.orgnr for o in observations):
        raise PanelError("Resultatene dekker ikke nøyaktig det samme utvalget")

    registered = [o for o in observations if o.status == PanelStatus.REGISTERED]
    elma = sum(1 for o in registered if o.on_elma is True)
    other = sum(1 for o in registered if o.on_elma is False)
    return {
        **_count(observations),
        "smp": {
            "elma": elma,
            "other": other,
            "unreadable": len(registered) - elma - other,
            "elma_share_of_registered": _share(elma, elma + other),
        },
        "by_size": {
            size: _count(o for o in observations if size_of[o.orgnr] == size)
            for size in SIZE_GROUPS
        },
        "errors": dict(
            sorted(Counter(o.error for o in observations if o.error).items())
        ),
        "needed_retry": sum(1 for o in observations if o.attempts > 1),
    }


def _pairs(pairs: Iterable[tuple[Observation, Observation]]) -> dict[str, Any]:
    tally = Counter[str]()
    for before, after in pairs:
        if PanelStatus.UNKNOWN in (before.status, after.status):
            tally["excluded_unknown"] += 1
        elif before.status == after.status:
            tally[f"unchanged_{'yes' if before.status == PanelStatus.REGISTERED else 'no'}"] += 1
        else:
            tally["new" if after.status == PanelStatus.REGISTERED else "lost"] += 1
    n = tally["new"] + tally["lost"] + tally["unchanged_yes"] + tally["unchanged_no"]
    result: dict[str, Any] = {
        "pairs": n,
        "excluded_unknown": tally["excluded_unknown"],
        "new": tally["new"],
        "lost": tally["lost"],
        "unchanged_registered": tally["unchanged_yes"],
        "unchanged_not_registered": tally["unchanged_no"],
    }
    if n:
        change, low, high = paired_change(tally["new"], tally["lost"], n)
        result |= {
            "share_before": round((tally["lost"] + tally["unchanged_yes"]) / n, 4),
            "share_after": round((tally["new"] + tally["unchanged_yes"]) / n, 4),
            "change": round(change, 4),
            "change_ci95": [round(low, 4), round(high, 4)],
        }
    return result


def compare(
    sample: Sequence[Company],
    before: Sequence[Observation],
    after: Sequence[Observation],
) -> dict[str, Any]:
    """Compare the two rounds company by company."""
    first = {o.orgnr: o for o in before}
    second = {o.orgnr: o for o in after}
    expected = {c.orgnr for c in sample}
    if first.keys() != expected or second.keys() != expected:
        raise PanelError("Før og etter dekker ikke det samme utvalget")

    both = {c: (first[c.orgnr], second[c.orgnr]) for c in sample}
    moves = Counter(
        "to_elma" if b.on_elma else "from_elma"
        for a, b in both.values()
        if None not in (a.on_elma, b.on_elma) and a.on_elma != b.on_elma
    )
    return {
        **_pairs(both.values()),
        "moved_to_elma": moves["to_elma"],
        "moved_from_elma": moves["from_elma"],
        "by_size": {
            size: _pairs(pair for company, pair in both.items() if company.size == size)
            for size in SIZE_GROUPS
        },
    }


# --- files ------------------------------------------------------------------


def _round_files(directory: Path, name: str) -> tuple[Path, ...]:
    """The files of a round in the order they get their names, the summary last."""
    compared = [directory / "sammenligning.json"] if name == "etter" else []
    return (directory / f"{name}.csv", *compared, directory / f"{name}.json")


def _rename_by_hand(waiting: Mapping[Path, Path]) -> str:
    listed = ", ".join(f"{temporary} skal hete {path.name}" for path, temporary in waiting.items())
    return f"Innholdet er helt. Gi filene riktig navn for hånd: {listed}"


def _interrupted(paths: Sequence[Path]) -> str:
    """Say how to finish a save that was cut off between two names, if it was.

    A real name proves that every file was complete under its temporary name.
    Older temporary files can be left from a run that was cut off before that,
    so only the newest one for each name is used.
    """
    if not any(path.exists() for path in paths):
        return ""
    waiting = {
        path: max(found, key=lambda file: file.stat().st_mtime_ns)
        for path in paths
        if not path.exists() and (found := list(path.parent.glob(f"{path.name}.*.tmp")))
    }
    return f". Lagringen ble avbrutt. {_rename_by_hand(waiting)}" if waiting else ""


def _refuse_overwrite(*paths: Path) -> None:
    for path in paths:
        if path.exists():
            raise PanelError(
                f"{path} finnes allerede og blir ikke overskrevet{_interrupted(paths)}"
            )


def _store(files: Mapping[Path, str]) -> None:
    """Write a set of files, and never replace an existing one.

    All files are finished under temporary names before the first one gets its
    real name, so a failed write leaves nothing. A run that is cut off between
    two names leaves the rest under temporary names: see :func:`_interrupted`.
    List the summary last: when it exists, the set is complete.
    """
    staged = {path: path.with_name(f"{path.name}.{os.getpid()}.tmp") for path in files}
    try:
        for path, temporary in staged.items():
            with temporary.open("w", newline="", encoding="utf-8") as handle:
                handle.write(files[path])
                handle.flush()
                os.fsync(handle.fileno())
        # Not _refuse_overwrite: it would point to the files that are deleted below.
        for path in files:
            if path.exists():
                raise PanelError(f"{path} finnes allerede og blir ikke overskrevet")
    except BaseException as exc:
        for temporary in staged.values():
            with suppress(OSError):
                temporary.unlink()
        if isinstance(exc, OSError):
            raise PanelError(f"Klarte ikke å skrive filene, ingenting er lagret: {exc}") from exc
        raise
    waiting = dict(staged)
    for path, temporary in staged.items():
        try:
            # Not os.replace: a link fails on every platform if the name is taken.
            os.link(temporary, path)
        except OSError as exc:
            raise PanelError(
                f"Kjøringen er ferdig, men {path} fikk ikke navnet sitt: {exc}. "
                f"{_rename_by_hand(waiting)}"
            ) from exc
        del waiting[path]
        with suppress(OSError):
            temporary.unlink()


def _csv_text(fields: Sequence[str], rows: Iterable[Sequence[object]]) -> str:
    buffer = StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    writer.writerow(fields)
    writer.writerows(rows)
    return buffer.getvalue()


def _json_text(content: Mapping[str, Any]) -> str:
    return json.dumps(content, ensure_ascii=False, indent=2) + "\n"


def _read_csv(path: Path, fields: Sequence[str]) -> list[dict[str, str]]:
    """Read a stored file with one row per company."""
    if not path.exists():
        raise PanelError(f"Fant ikke {path}")
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter=";")
        missing = [name for name in fields if name not in (reader.fieldnames or ())]
        if missing:
            raise PanelError(f"{path} mangler kolonner: {', '.join(missing)}")
        rows = list(reader)
    if len({row["orgnr"] for row in rows}) != len(rows):
        raise PanelError(f"{path} har samme organisasjonsnummer flere ganger")
    return rows


def _read_json(path: Path, stored_with: Sequence[Path] = ()) -> dict[str, Any]:
    if not path.exists():
        raise PanelError(f"Fant ikke {path}{_interrupted(stored_with)}")
    content: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return content


def _only_known(path: Path, column: str, values: Iterable[str], known: Iterable[str]) -> None:
    """An unknown value must stop the run, or it would be counted as a "no"."""
    strange = sorted({str(value) for value in values} - set(known))
    if strange:
        raise PanelError(f"{path} har ukjent verdi i «{column}»: {', '.join(map(repr, strange))}")


def read_sample(directory: Path) -> list[Company]:
    path = directory / "utvalg.csv"
    rows = _read_csv(path, _SAMPLE_FIELDS)
    _only_known(path, "ansatte_gruppe", (row["ansatte_gruppe"] for row in rows), SIZE_GROUPS)
    return [Company(row["orgnr"], row["ansatte_gruppe"]) for row in rows]


def read_observations(path: Path) -> list[Observation]:
    on_elma = {"1": True, "0": False, "": None}
    rows = _read_csv(path, _RESULT_FIELDS)
    _only_known(path, "status", (row["status"] for row in rows), _PANEL_STATUSES)
    _only_known(path, "on_elma", (row["on_elma"] for row in rows), on_elma)
    return [
        Observation(
            row["orgnr"], row["status"], row["smp_host"], on_elma[row["on_elma"]],
            row["checked_at"], int(row["attempts"]), row["error"],
        )
        for row in rows
    ]


def _read_controls(path: Path) -> dict[str, str]:
    rows = _read_csv(path, _CONTROL_FIELDS)
    _only_known(path, "status", (row["status"] for row in rows), _CONTROL_STATUSES)
    known = {row["orgnr"]: row["status"] for row in rows}
    if not set(known.values()) - {Status.NOT_REGISTERED}:
        raise PanelError(f"{path} har ingen registrerte selskaper å kontrollere mot")
    return known


def _observations_text(observations: Iterable[Observation]) -> str:
    return _csv_text(
        _RESULT_FIELDS,
        (
            (
                o.orgnr, o.status, o.smp_host,
                "" if o.on_elma is None else int(o.on_elma),
                o.checked_at, o.attempts, o.error,
            )
            for o in observations
        ),
    )


# --- the commands -----------------------------------------------------------


def _file_digest(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        raise PanelError(f"Kan ikke lese {path}: {exc}") from exc


def run_draw(
    register: Path,
    directory: Path,
    *,
    source_date: str,
    n: int = DEFAULT_SAMPLE_SIZE,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Draw the sample once and store it. The same file and seed repeat it."""
    sample_path, meta_path = directory / "utvalg.csv", directory / "utvalg.json"
    _refuse_overwrite(sample_path, meta_path)
    frame = read_frame(register)
    sample = draw_sample(frame.companies, n, seed)
    file_digest = _file_digest(register)
    in_frame = Counter(c.size for c in frame.companies)
    in_sample = Counter(c.size for c in sample)
    meta: dict[str, Any] = {
        "population": (
            "AS i Merverdiavgiftsregisteret, ikke konkurs, ikke under avvikling, "
            "ikke under tvangsavvikling eller tvangsoppløsning"
        ),
        "source": "https://data.brreg.no/enhetsregisteret/api/enheter/lastned/csv",
        "source_date": source_date,
        "source_sha256": file_digest,
        "rows_in_file": frame.rows_in_file,
        "as_in_vat_register": frame.vat_registered_as,
        "population_size": len(frame.companies),
        "population_sha256": frame.digest,
        "method": "random.Random(seed).sample(range(population_size), n) on sorted orgnr",
        "seed": seed,
        "n": n,
        "by_size": {
            size: {"population": in_frame[size], "sample": in_sample[size]}
            for size in SIZE_GROUPS
        },
        "drawn_at": _now(),
    }
    directory.mkdir(parents=True, exist_ok=True)
    _store({
        sample_path: _csv_text(_SAMPLE_FIELDS, ((c.orgnr, c.size) for c in sample)),
        meta_path: _json_text(meta),
    })
    return meta


def _sml_lookup(resolver: dns.resolver.Resolver) -> Lookup:
    return lambda orgnr: resolve_smp(orgnr, resolver=resolver, timeout=6.0)


def run_round(
    name: str,
    directory: Path,
    *,
    controls: Path,
    nameservers: Sequence[str] = MAIN_NAMESERVERS,
    workers: int = 30,
) -> dict[str, Any]:
    """Measure the stored sample as round ``foer`` or ``etter``.

    The round ``etter`` is also compared with ``foer``, and the comparison is
    stored next to it.
    """
    paths = _round_files(directory, name)
    is_after = name == "etter"
    _refuse_overwrite(*paths)
    # Everything that can be wrong in the stored files must stop the run here,
    # and not after the lookups.
    sample = read_sample(directory)
    meta = _read_json(directory / "utvalg.json")
    before = read_observations(directory / "foer.csv") if is_after else []
    if is_after:
        compare(sample, before, before)  # stops unless "before" covers the sample
    known = _read_controls(controls)

    resolver = make_resolver(nameservers)
    lookup = _sml_lookup(resolver)
    check_resolver(resolver)
    started = _now()
    observations = measure(
        (c.orgnr for c in sample), lookup, workers=workers,
        max_unknown=MAX_UNKNOWN_SHARE * len(sample),
    )
    finished = _now()
    control = check_controls(known, measure(known, lookup, workers=workers))
    if control["known_registered_confirmed"] < MIN_CONTROL_SHARE * control["known_registered"]:
        raise PanelError(f"Kontrollene stemmer ikke: {control}. Ingenting er lagret")
    check_resolver(resolver)

    summary: dict[str, Any] = {
        "round": name,
        "started_at": started,
        "finished_at": finished,
        "method": "DNS (NAPTR) against Peppol SML, no SMP lookup",
        "zone": ZONE_PROD,
        "nameservers": list(nameservers),
        **{key: meta[key] for key in ("seed", "source", "source_date", "population_size")},
        **summarise(sample, observations),
        "interval": "Wilson, 95 %, unknown left out",
        "controls": control,
    }
    comparison = compare(sample, before, observations) if is_after else None
    texts = [_observations_text(observations)]
    if comparison is not None:
        texts.append(_json_text({
            "before": before[0].checked_at,
            "after": started,
            **comparison,
            "interval": "Bonett-Price adjusted Wald for paired shares, 95 %",
        }))
    texts.append(_json_text(summary))
    _store(dict(zip(paths, texts, strict=True)))
    return summary if comparison is None else {**summary, "comparison": comparison}


def run_stability(
    name: str,
    directory: Path,
    *,
    n: int = 300,
    nameservers: Sequence[str] = SECOND_NAMESERVERS,
    workers: int = 20,
) -> dict[str, Any]:
    """Repeat a random part of a round later, through another resolver.

    The result cannot be replaced, so a run that is too early is refused.
    """
    result_path = directory / f"{name}-stabilitet.csv"
    summary_path = directory / f"{name}-stabilitet.json"
    _refuse_overwrite(result_path, summary_path)
    # The summary is written last, so a round without one is not complete.
    measured = _read_json(directory / f"{name}.json", _round_files(directory, name))
    finished = datetime.fromisoformat(measured["finished_at"])
    first = {o.orgnr: o for o in read_observations(directory / f"{name}.csv")}
    if not 1 <= n <= len(first):
        raise PanelError(f"Kan ikke gjenta {n} av {len(first)} selskaper")
    waited = datetime.fromisoformat(_now()) - finished
    if waited < MIN_STABILITY_WAIT:
        raise PanelError(
            f"Runden ble ferdig {finished.astimezone():%Y-%m-%d kl. %H.%M.%S}. Vent til "
            f"{finished.astimezone() + MIN_STABILITY_WAIT:%H.%M.%S} med stabilitetsrunden"
        )
    seed = DEFAULT_SEED + 1
    picked = random.Random(seed).sample(sorted(first), n)

    resolver = make_resolver(nameservers)
    check_resolver(resolver)
    started = _now()
    again = measure(
        picked, _sml_lookup(resolver), workers=workers, max_unknown=MAX_UNKNOWN_SHARE * n
    )
    repeated = _now()
    check_resolver(resolver)

    tally = Counter[str]()
    for obs in again:
        earlier = first[obs.orgnr]
        if PanelStatus.UNKNOWN in (obs.status, earlier.status):
            tally["unknown"] += 1
        elif (obs.status, obs.smp_host) == (earlier.status, earlier.smp_host):
            tally["same"] += 1
        else:
            tally["different"] += 1
    summary: dict[str, Any] = {
        "round": name,
        "started_at": started,
        "finished_at": repeated,
        "nameservers": list(nameservers),
        "seed": seed,
        "n": n,
        "same": tally["same"],
        "different": tally["different"],
        "unknown": tally["unknown"],
        "different_ci95": [
            round(x, 4) for x in wilson(tally["different"], tally["same"] + tally["different"])
        ],
    }
    _store({result_path: _observations_text(again), summary_path: _json_text(summary)})
    return summary


def _iso_date(text: str) -> date:
    try:
        return datetime.fromisoformat(text).date()
    except ValueError as exc:
        raise PanelError(f"Datoen må skrives med tall som ÅÅÅÅ-MM-DD, ikke {text!r}") from exc


def _local_day(timestamp: str) -> date:
    """The day on the clock here. Stored times are UTC, the register's date is not."""
    return datetime.fromisoformat(timestamp).astimezone().date()


def run_exits(
    register: Path, directory: Path, *, source_date: str, other_day: bool = False
) -> dict[str, Any]:
    """Put the figure for companies that still qualify beside the main figure.

    The main figure covers every company as drawn. The second one leaves out the
    companies that no longer meet the requirements for the sample, according to
    a register file from the day of the "after" round. Only counts are stored.
    A date from another day is most likely a slip, so it stops the run unless
    ``other_day`` says that it is intended.
    """
    result_path = directory / "frafall.json"
    _refuse_overwrite(result_path)
    meta = _read_json(directory / "utvalg.json")
    sample = read_sample(directory)
    before = read_observations(directory / "foer.csv")
    after = read_observations(directory / "etter.csv")
    compare(sample, before, after)  # stops unless both rounds cover the sample
    round_files = _round_files(directory, "etter")
    measured_at = _read_json(directory / "etter.json", round_files)["started_at"]
    measured_day = _local_day(measured_at)

    register_day = _iso_date(source_date)
    if register_day <= _iso_date(meta["source_date"]):
        raise PanelError(f"Registerfila må være nyere enn utvalget ({meta['source_date']})")
    if register_day > (today := _local_day(_now())):
        raise PanelError(
            f"Registerfila kan ikke være fra {register_day}, for i dag er {today}. "
            "Datoen står i filnavnet i svaret fra curl"
        )
    if register_day != measured_day and not other_day:
        raise PanelError(
            f"Registerfila er fra {register_day}, målingen fra {measured_day}. De skal være fra "
            "samme dag. Datoen står i filnavnet i svaret fra curl. Er den riktig, legg til "
            "--annen-dag"
        )
    digest = _file_digest(register)
    if digest == meta["source_sha256"]:
        raise PanelError("Dette er registerfila utvalget ble trukket fra. Last ned en ny")
    rows, exits = read_exits(register, sample)
    if rows < MIN_REGISTER_SHARE * meta["rows_in_file"]:
        raise PanelError(
            f"Registerfila har {rows} rader mot {meta['rows_in_file']} da utvalget ble "
            "trukket. Den er trolig ikke hel, last den ned på nytt"
        )

    later = {o.orgnr: o for o in after}
    pairs = [(b, later[b.orgnr]) for b in before]
    lost = [
        b.orgnr for b, a in pairs
        if (b.status, a.status) == (PanelStatus.REGISTERED, PanelStatus.NOT_REGISTERED)
    ]

    def figures(chosen: Sequence[tuple[Observation, Observation]]) -> dict[str, Any]:
        return {
            "before": _count(b for b, _ in chosen),
            "after": _count(a for _, a in chosen),
            "paired": _pairs(chosen),
        }

    def by_reason(orgnrs: Iterable[str]) -> dict[str, int]:
        tally = Counter(exits[o] for o in orgnrs if o in exits)
        return {reason: tally[reason] for reason in EXIT_REASONS}

    summary: dict[str, Any] = {
        "requirements": meta["population"],
        "source": meta["source"],
        "source_date": source_date,
        "source_sha256": digest,
        "rows_in_file": rows,
        "measured_at": measured_at,
        "days_from_measurement": (register_day - measured_day).days,
        "all_drawn": figures(pairs),
        "still_qualify": figures([p for p in pairs if p[0].orgnr not in exits]),
        "no_longer_qualify": {"n": len(exits), "reasons": by_reason(exits)},
        "deregistered": {
            "n": len(lost),
            "no_longer_qualify": sum(1 for o in lost if o in exits),
            "reasons": by_reason(lost),
        },
        "reason_rule": "each company once, under the first reason that fits, in this order",
        "interval": "Wilson for shares, Bonett-Price for the paired change, 95 %",
    }
    _store({result_path: _json_text(summary)})
    return summary
