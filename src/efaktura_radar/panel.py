"""Before/after panel: how many VAT-registered limited companies are in Peppol?

One fixed random sample is looked up twice, before and after the duty to send
e-invoices starts on 2027-01-01. The same companies are compared pairwise, so
the change is not blurred by drawing two different samples.

    register file -> frame -> sample -> DNS (SML) -> per-company result -> summary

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

Only the organisation number and a size group are stored: no names, addresses,
e-mail or phone numbers.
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
import random
import secrets
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import dns.exception
import dns.resolver

from .orgnr import is_valid
from .sml import SCHEME, ZONE_PROD, SmlResult, resolve_smp

__all__ = [
    "DEFAULT_DIR",
    "DEFAULT_SAMPLE_SIZE",
    "DEFAULT_SEED",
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
    "read_frame",
    "run_draw",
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

Lookup = Callable[[str], SmlResult]


class PanelError(RuntimeError):
    """The round cannot be trusted, or a file would be overwritten."""


class PanelStatus:
    """Outcomes. Plain strings, because they go straight into the CSV."""

    REGISTERED = "registrert"
    NOT_REGISTERED = "ikke_registrert"
    UNKNOWN = "ukjent"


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


def read_frame(path: Path) -> Frame:
    """Read the full open register (gzip CSV) and keep the population.

    Kept: limited companies (AS) in the VAT register that are not bankrupt, not
    being wound up and not being dissolved.
    """
    companies: list[Company] = []
    rows = 0
    vat_registered = 0
    with gzip.open(path, "rt", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, [])
        missing = [name for name in _REQUIRED_COLUMNS if name not in header]
        if missing:
            raise PanelError(f"Registerfila mangler kolonner: {', '.join(missing)}")
        orgnr, form, vat, bankrupt, winding_up, forced, employees, has_employees = (
            header.index(name) for name in _REQUIRED_COLUMNS
        )
        for row in reader:
            rows += 1
            if row[form] != "AS" or row[vat] != "true":
                continue
            vat_registered += 1
            if any(row[column] != "false" for column in (bankrupt, winding_up, forced)):
                continue
            if not is_valid(row[orgnr]):
                raise PanelError(f"Ugyldig organisasjonsnummer i registerfila: {row[orgnr]!r}")
            companies.append(
                Company(row[orgnr], size_group(row[employees], row[has_employees]))
            )
    companies.sort(key=lambda c: c.orgnr)
    if len({c.orgnr for c in companies}) != len(companies):
        raise PanelError("Registerfila har samme organisasjonsnummer flere ganger")
    return Frame(tuple(companies), rows, vat_registered)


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


def _observe(orgnr: str, lookup: Lookup, attempts: int, pause: float) -> Observation:
    result = lookup(orgnr)
    used = 1
    while result.error is not None and used < attempts:
        time.sleep(pause * 2 ** (used - 1))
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
    pause: float = 1.0,
) -> list[Observation]:
    """Look up every company, retry errors, and return the results sorted."""
    if not 1 <= workers <= MAX_WORKERS:
        raise ValueError(f"workers must be between 1 and {MAX_WORKERS}")
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        found = pool.map(lambda o: _observe(o, lookup, attempts, pause), orgnrs)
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
    """
    tally = Counter[str]()
    for obs in observed:
        was_registered = known[obs.orgnr] != "ikke_registrert"
        side = "registered" if was_registered else "not_registered"
        tally[f"known_{side}"] += 1
        expected = PanelStatus.REGISTERED if was_registered else PanelStatus.NOT_REGISTERED
        if obs.status == expected:
            tally[f"known_{side}_confirmed"] += 1
        elif obs.status == PanelStatus.UNKNOWN:
            tally["unknown"] += 1
    return {
        key: tally[key]
        for key in (
            "known_registered",
            "known_registered_confirmed",
            "known_not_registered",
            "known_not_registered_confirmed",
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


def _refuse_overwrite(*paths: Path) -> None:
    for path in paths:
        if path.exists():
            raise PanelError(f"{path} finnes allerede og blir ikke overskrevet")


def _write_csv(path: Path, fields: Sequence[str], rows: Iterable[Sequence[object]]) -> None:
    with path.open("x", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, delimiter=";", lineterminator="\n")
        writer.writerow(fields)
        writer.writerows(rows)


def _write_json(path: Path, content: Mapping[str, Any]) -> None:
    with path.open("x", newline="\n", encoding="utf-8") as handle:
        handle.write(json.dumps(content, ensure_ascii=False, indent=2) + "\n")


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        raise PanelError(f"Fant ikke {path}")
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle, delimiter=";"))


def read_sample(directory: Path) -> list[Company]:
    rows = _read_csv(directory / "utvalg.csv")
    return [Company(row["orgnr"], row["ansatte_gruppe"]) for row in rows]


def read_observations(path: Path) -> list[Observation]:
    on_elma = {"1": True, "0": False, "": None}
    return [
        Observation(
            row["orgnr"], row["status"], row["smp_host"], on_elma[row["on_elma"]],
            row["checked_at"], int(row["attempts"]), row["error"],
        )
        for row in _read_csv(path)
    ]


def _write_observations(path: Path, observations: Iterable[Observation]) -> None:
    _write_csv(
        path,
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
    with register.open("rb") as handle:
        file_digest = hashlib.file_digest(handle, "sha256").hexdigest()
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
    _write_csv(sample_path, _SAMPLE_FIELDS, ((c.orgnr, c.size) for c in sample))
    _write_json(meta_path, meta)
    return meta


def _sml_lookup(resolver: dns.resolver.Resolver) -> Lookup:
    return lambda orgnr: resolve_smp(orgnr, resolver=resolver, timeout=6.0)


def _trusted(observations: Sequence[Observation]) -> None:
    unknown = sum(1 for o in observations if o.status == PanelStatus.UNKNOWN)
    if unknown > MAX_UNKNOWN_SHARE * len(observations):
        raise PanelError(
            f"{unknown} av {len(observations)} oppslag feilet. Ingenting er lagret, prøv igjen"
        )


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
    result_path, summary_path = directory / f"{name}.csv", directory / f"{name}.json"
    comparison_path = directory / "sammenligning.json"
    is_after = name == "etter"
    _refuse_overwrite(result_path, summary_path, *([comparison_path] if is_after else []))
    sample = read_sample(directory)
    meta = json.loads((directory / "utvalg.json").read_text(encoding="utf-8"))
    before = read_observations(directory / "foer.csv") if is_after else []
    known = {row["orgnr"]: row["status"] for row in _read_csv(controls)}

    resolver = make_resolver(nameservers)
    lookup = _sml_lookup(resolver)
    check_resolver(resolver)
    started = _now()
    observations = measure((c.orgnr for c in sample), lookup, workers=workers)
    finished = _now()
    _trusted(observations)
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
    _write_observations(result_path, observations)
    _write_json(summary_path, summary)
    if comparison is not None:
        _write_json(
            comparison_path,
            {
                "before": before[0].checked_at,
                "after": started,
                **comparison,
                "interval": "Bonett-Price adjusted Wald for paired shares, 95 %",
            },
        )
        summary["comparison"] = comparison
    return summary


def run_stability(
    name: str,
    directory: Path,
    *,
    n: int = 300,
    nameservers: Sequence[str] = SECOND_NAMESERVERS,
    workers: int = 20,
) -> dict[str, Any]:
    """Repeat a random part of a round later, through another resolver."""
    result_path = directory / f"{name}-stabilitet.csv"
    summary_path = directory / f"{name}-stabilitet.json"
    _refuse_overwrite(result_path, summary_path)
    first = {o.orgnr: o for o in read_observations(directory / f"{name}.csv")}
    seed = DEFAULT_SEED + 1
    picked = random.Random(seed).sample(sorted(first), n)

    resolver = make_resolver(nameservers)
    check_resolver(resolver)
    started = _now()
    again = measure(picked, _sml_lookup(resolver), workers=workers)
    _trusted(again)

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
        "finished_at": _now(),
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
    _write_observations(result_path, again)
    _write_json(summary_path, summary)
    return summary
