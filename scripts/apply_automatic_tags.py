import argparse
import asyncio
import multiprocessing
import os
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass

import aiohttp
import asyncpg
from botocore.exceptions import BotoCoreError, ClientError

from app.database.core import Database
from app.services import conversion
from app.services.storage import Storage, StorageError
from app.settings import Config, Constants
from app.tags import DYNAMIC_STAGES_TAG, automatic_tags, combine, manual_part
from scripts._common import (
    add_config_argument,
    add_constants_argument,
    read_config,
    read_constants,
    small_pool,
)

DEFAULT_CONCURRENCY = 2
PROGRESS_SECONDS = 5.0
SHOWN_ROWS = 20
STORAGE_ERRORS = (
    ClientError,
    BotoCoreError,
    aiohttp.ClientError,
    StorageError,
    OSError,
)

CHARTS_QUERY = """
    SELECT id, storage_owner, chart_file_hash, chart_seconds, tags
    FROM charts
    WHERE chart_file_hash IS NOT NULL
    ORDER BY id
"""

UPDATE_QUERY = """
    UPDATE charts SET tags = $2
    WHERE id = $1 AND tags = $3 AND chart_file_hash = $4
"""


class ScanFailure(Exception):
    """A chart whose level data couldn't be checked.

    Attributes:
        reason: Short reason, used to group failures.
        detail: What went wrong.
    """

    def __init__(self, reason: str, detail: str) -> None:
        """Create a failure.

        Args:
            reason: Short reason, used to group failures.
            detail: What went wrong.
        """
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class StoredChart:
    """A chart and its current tags.

    Attributes:
        chart_id: Chart id.
        storage_owner: Account the chart's files are stored under, the first segment of its keys.
        chart_hash: Level data hash.
        chart_seconds: Time of the last note.
        tags: Official tags now stored.
    """

    chart_id: str
    storage_owner: str
    chart_hash: str
    chart_seconds: float
    tags: list[str]


class Scanner:
    """Checks level data for dynamic stages in capped child processes, a few at a time.

    Attributes:
        storage: Open storage client.
        limit: Largest decompressed level data size accepted.
        memory_limit: Largest memory one checking process may use, in bytes.
        slots: Charts checked at once.
        concurrency: Checking processes.
        processes: Processes reading level data.
    """

    def __init__(self, storage: Storage, limit: int, memory_limit: int, concurrency: int) -> None:
        """Create a scanner.

        Args:
            storage: Open storage client.
            limit: Largest decompressed level data size accepted.
            memory_limit: Largest memory one checking process may use, in bytes.
            concurrency: Charts checked at once.
        """
        self.storage = storage
        self.limit = limit
        self.memory_limit = memory_limit
        self.slots = asyncio.Semaphore(concurrency)
        self.concurrency = concurrency
        self.processes = self._pool()

    def _pool(self) -> ProcessPoolExecutor:
        """Start checking processes capped like the API's conversion children.

        Returns:
            ProcessPoolExecutor: The pool.
        """
        return ProcessPoolExecutor(
            max_workers=self.concurrency,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=conversion.confine,
            initargs=(self.memory_limit, os.getpid()),
        )

    def close(self) -> None:
        """Stop the checking processes."""
        self.processes.shutdown(wait=False, cancel_futures=True)

    async def dynamic_stages(self, chart: StoredChart) -> bool:
        """Download a chart's level data and check it for dynamic stage features.

        Args:
            chart: The chart.

        Returns:
            bool: Whether the chart uses dynamic stages.
        """
        async with self.slots:
            key = f"{chart.storage_owner}/{chart.chart_id}/{chart.chart_hash}"
            try:
                stored = await self.storage.get(key)
            except STORAGE_ERRORS as error:
                raise ScanFailure("download failed", f"{key}: {error!r}") from None
            if stored is None:
                raise ScanFailure("file missing", key)
            pool = self.processes
            try:
                return await asyncio.get_running_loop().run_in_executor(
                    pool, conversion.level_data_uses_dynamic_stages, stored[0], self.limit
                )
            except BrokenProcessPool:
                if self.processes is pool:
                    self.processes = self._pool()
                    pool.shutdown(wait=False, cancel_futures=True)
                raise ScanFailure(
                    "chart unreadable", "the checking process crashed or ran out of memory"
                ) from None
            except Exception as error:
                raise ScanFailure("chart unreadable", repr(error)) from None


async def load_charts(database: Database) -> list[StoredChart]:
    """Read every chart with level data.

    Args:
        database: Open database pool.

    Returns:
        list[StoredChart]: The charts.
    """
    async with database.connection() as connection:
        rows = await connection.fetch(CHARTS_QUERY)
    return [
        StoredChart(
            chart_id=row["id"],
            storage_owner=row["storage_owner"],
            chart_hash=row["chart_file_hash"],
            chart_seconds=float(row["chart_seconds"]),
            tags=list(row["tags"]),
        )
        for row in rows
    ]


def tags_for(chart: StoredChart, constants: Constants, dynamic_stages: bool) -> list[str]:
    """Work out a chart's official tags with its automatic tags applied.

    Args:
        chart: The chart.
        constants: Validated constants.yml.
        dynamic_stages: Whether the chart uses dynamic stages.

    Returns:
        list[str]: The chosen tags kept, plus the automatic ones.
    """
    limits = constants.charts
    automatic = automatic_tags(
        chart.chart_seconds, dynamic_stages, limits.long_chart_seconds, limits.short_chart_seconds
    )
    return combine(manual_part(chart.tags), automatic)


async def apply(
    database: Database, scanner: Scanner, constants: Constants, charts: list[StoredChart]
) -> tuple[Counter[str], list[str], list[tuple[StoredChart, ScanFailure]]]:
    """Check each chart and store its automatic tags as soon as they are known.

    Args:
        database: Open database pool.
        scanner: The scanner.
        constants: Validated constants.yml.
        charts: Charts to check.

    Returns:
        tuple[Counter[str], list[str], list[tuple[StoredChart, ScanFailure]]]: How many charts
            got each outcome, the ids of charts tagged with dynamic stages, and the charts whose
            level data couldn't be checked.
    """

    async def one(chart: StoredChart) -> tuple[StoredChart, bool | ScanFailure]:
        """Check one chart.

        Args:
            chart: The chart.

        Returns:
            tuple[StoredChart, bool | ScanFailure]: The chart and its dynamic stage flag or failure.
        """
        try:
            return chart, await scanner.dynamic_stages(chart)
        except ScanFailure as error:
            return chart, error

    outcomes: Counter[str] = Counter()
    dynamic: list[str] = []
    failures: list[tuple[StoredChart, ScanFailure]] = []
    last = time.monotonic()
    for done, task in enumerate(asyncio.as_completed([one(chart) for chart in charts]), 1):
        chart, result = await task
        if isinstance(result, ScanFailure):
            failures.append((chart, result))
            result = DYNAMIC_STAGES_TAG in chart.tags
        if result:
            dynamic.append(chart.chart_id)
        tags = tags_for(chart, constants, result)
        if tags == chart.tags:
            outcomes["unchanged"] += 1
        else:
            async with database.connection() as connection:
                status = await connection.execute(
                    UPDATE_QUERY, chart.chart_id, tags, chart.tags, chart.chart_hash
                )
            outcomes["updated" if status.endswith(" 1") else "changed meanwhile"] += 1
        if time.monotonic() - last >= PROGRESS_SECONDS:
            last = time.monotonic()
            print(f"  checked {done}/{len(charts)}", flush=True)
    return outcomes, dynamic, failures


def report(
    outcomes: Counter[str], dynamic: list[str], failures: list[tuple[StoredChart, ScanFailure]]
) -> None:
    """Print what the run changed and the charts that couldn't be checked.

    Args:
        outcomes: How many charts got each outcome.
        dynamic: Ids of charts using dynamic stages.
        failures: Charts and why they failed.
    """
    print(
        f"Updated {outcomes['updated']}, unchanged {outcomes['unchanged']}, "
        f"skipped {outcomes['changed meanwhile']} edited during the run."
    )
    print(f"{len(dynamic)} chart(s) use dynamic stages:")
    for chart_id in sorted(dynamic)[:SHOWN_ROWS]:
        print(f"  {chart_id}")
    if len(dynamic) > SHOWN_ROWS:
        print(f"  ...and {len(dynamic) - SHOWN_ROWS} more")
    if not failures:
        return
    counts = Counter(failure.reason for _, failure in failures)
    print(
        f"\nCouldn't check {len(failures)} chart(s) for dynamic stages; they still got long and "
        "short, and kept their dynamic stages tag as it was:"
    )
    for reason, count in counts.most_common():
        print(f"  {reason}: {count}")
    for chart, failure in failures[:SHOWN_ROWS]:
        print(f"  {chart.chart_id}: {failure}")
    if len(failures) > SHOWN_ROWS:
        print(f"  ...and {len(failures) - SHOWN_ROWS} more")


async def run(args: argparse.Namespace) -> None:
    """Find every chart and optionally apply its automatic tags.

    Args:
        args: Parsed command line.
    """
    config: Config = read_config(args.config)
    constants = read_constants(args.constants)
    database = Database()
    await database.open(small_pool(config.database))
    storage = Storage(config.storage)
    await storage.open()
    scanner = Scanner(
        storage,
        config.charts.max_decompressed_size,
        config.charts.conversion_memory_limit,
        args.concurrency,
    )
    try:
        charts = await load_charts(database)
        limits = constants.charts
        lengths = Counter(
            "long"
            if chart.chart_seconds > limits.long_chart_seconds
            else "short"
            if chart.chart_seconds < limits.short_chart_seconds
            else "neither"
            for chart in charts
        )
        print(
            f"{len(charts)} chart(s) to check: {lengths['long']} long, {lengths['short']} short; "
            "dynamic stages are found by downloading each chart."
        )
        if not args.apply:
            print("Dry run, nothing was downloaded or changed. Re-run with --apply.")
            return
        report(*await apply(database, scanner, constants, charts))
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as error:
        raise SystemExit(f"database error: {error!r}") from None
    finally:
        scanner.close()
        await storage.close()
        await database.close()


def main() -> None:
    """Parse the command line and run the tagging."""
    parser = argparse.ArgumentParser(
        description=(
            "Give every chart its automatic tags (long, short, dynamic stages) from its stored "
            "length and level data, keeping the tags its owner or staff chose. Safe to run while "
            "the API is up and to run again. Dry run by default."
        )
    )
    add_config_argument(parser)
    add_constants_argument(parser)
    parser.add_argument("--apply", action="store_true", help="download charts and store the tags")
    parser.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=f"charts checked at once (default: {DEFAULT_CONCURRENCY})",
    )
    args = parser.parse_args()
    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
