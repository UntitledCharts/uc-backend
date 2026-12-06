import argparse
import asyncio
import contextlib
import importlib.metadata
import io
import itertools
import json
import multiprocessing
import os
import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TextIO

import aiohttp
import asyncpg
from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image

from app.database import charts as charts_db
from app.database.core import Database
from app.services.chart_files import render_backgrounds, sha1
from app.services.storage import Storage, StorageError
from app.settings import Config
from scripts._common import add_config_argument, format_bytes, read_config, small_pool

CUTOFF = "2026-11-30T06:51:50Z"
LIBRARY = "pjsk_background_gen_PIL"
LIBRARY_COMMIT = "cb4f0778a3c392d51bbe80ba34b9d7d168805e9c"
LIBRARY_SOURCE = "git+https://github.com/UntitledCharts/pjsekai-background-gen-pillow-upd"
PROGRESS_FILE = "scripts/dumps/regenerate_backgrounds.done"
PROGRESS_SECONDS = 10.0
SHOWN_ROWS = 20
# one render already spreads over cores so single-threaded processes go faster
SINGLE_THREAD = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
)
STORAGE_ERRORS = (ClientError, BotoCoreError, aiohttp.ClientError, StorageError, OSError)
DATABASE_ERRORS = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError)

CHARTS_QUERY = """
    SELECT id, storage_owner, jacket_file_hash, background_v1_file_hash, background_v3_file_hash,
           deleted_at IS NOT NULL AS deleted
    FROM charts
    WHERE created_at < $1
    ORDER BY jacket_file_hash, id
"""
FILE_LIST = ", ".join(charts_db.FILE_COLUMNS)
UPDATE_QUERY = f"""
    UPDATE charts SET background_v1_file_hash = $2, background_v3_file_hash = $3
    WHERE id = $1 AND jacket_file_hash = $4
      AND background_v1_file_hash = $5 AND background_v3_file_hash = $6
    RETURNING {FILE_LIST}
"""
FILES_QUERY = f"SELECT {FILE_LIST} FROM charts WHERE id = $1"


class ChartFailure(Exception):
    """Raised when a chart's backgrounds can't be regenerated.

    Attributes:
        reason: Failure category shown in the summary.
        detail: What went wrong.
    """

    def __init__(self, reason: str, detail: str) -> None:
        """Create a failure.

        Args:
            reason: Failure category shown in the summary.
            detail: What went wrong.
        """
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class StoredChart:
    """A chart as read before the run.

    Attributes:
        chart_id: Chart id.
        storage_owner: Account the chart's files are stored under, the first segment of its keys.
        v1: Hash of its v1 background.
        v3: Hash of its v3 background.
        deleted: Whether it's soft-deleted.
    """

    chart_id: str
    storage_owner: str
    v1: str
    v3: str
    deleted: bool


@dataclass(frozen=True)
class Group:
    """Charts sharing a jacket, rendered once.

    Attributes:
        jacket: Hash of the jacket.
        charts: The charts.
    """

    jacket: str
    charts: list[StoredChart]


@dataclass
class Stats:
    """Counters of an --apply run.

    Attributes:
        groups: Jackets to render.
        charts: Charts to update.
        rendered: Jackets rendered.
        done: Charts finished, whatever the outcome.
        updated: Charts given new backgrounds.
        current: Charts that already had them.
        skipped: Charts that changed meanwhile, by reason.
        failed: Charts that failed, by reason.
        leftovers: Old files that couldn't be deleted.
        downloaded: Bytes downloaded.
        uploaded: Bytes uploaded.
        started: Monotonic start time.
    """

    groups: int
    charts: int
    rendered: int = 0
    done: int = 0
    updated: int = 0
    current: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    failed: Counter[str] = field(default_factory=Counter)
    leftovers: int = 0
    downloaded: int = 0
    uploaded: int = 0
    started: float = field(default_factory=time.monotonic)


@dataclass
class Run:
    """Shared state of an --apply run.

    Attributes:
        database: Open database pool.
        storage: Open storage client.
        workers: Rendering processes.
        processes: The pool rendering backgrounds, replaced when it breaks.
        progress: File listing finished charts, one id per line.
        stats: Counters.
    """

    database: Database
    storage: Storage
    workers: int
    processes: ProcessPoolExecutor
    progress: TextIO
    stats: Stats


def render(jacket: bytes) -> tuple[bytes, bytes]:
    """Render a stored jacket's backgrounds, as an upload of that jacket would.

    Args:
        jacket: The stored jacket PNG.

    Returns:
        tuple[bytes, bytes]: The v1 and v3 background PNGs.
    """
    with Image.open(io.BytesIO(jacket)) as image:
        return render_backgrounds(image.convert("RGBA"))


def rendering_pool(workers: int) -> ProcessPoolExecutor:
    """Start the rendering processes, single-threaded each.

    Args:
        workers: Number of processes.

    Returns:
        ProcessPoolExecutor: The pool.
    """
    for name in SINGLE_THREAD:
        os.environ[name] = "1"
    return ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"))


def installed_commit() -> str | None:
    """Read which commit of the background library is installed.

    Returns:
        str | None: The commit, or None when it isn't installed from git.
    """
    try:
        text = importlib.metadata.distribution(LIBRARY).read_text("direct_url.json")
    except importlib.metadata.PackageNotFoundError:
        return None
    return json.loads(text).get("vcs_info", {}).get("commit_id") if text else None


def read_progress(path: Path) -> set[str]:
    """Read the charts an earlier run finished.

    Args:
        path: Progress file.

    Returns:
        set[str]: Their ids.
    """
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


async def load_groups(database: Database, cutoff: datetime, finished: set[str]) -> list[Group]:
    """Read the charts created before the cutoff that aren't finished, grouped by jacket.

    Args:
        database: Open database pool.
        cutoff: Charts created before this get new backgrounds.
        finished: Charts an earlier run finished.

    Returns:
        list[Group]: The groups.
    """
    async with database.connection() as connection:
        rows = await connection.fetch(CHARTS_QUERY, cutoff)
    charts = [
        (
            row["jacket_file_hash"],
            StoredChart(
                row["id"],
                row["storage_owner"],
                row["background_v1_file_hash"],
                row["background_v3_file_hash"],
                row["deleted"],
            ),
        )
        for row in rows
        if row["id"] not in finished
    ]
    return [
        Group(jacket, [chart for _, chart in members])
        for jacket, members in itertools.groupby(charts, key=lambda pair: pair[0])
    ]


async def download_jacket(run: Run, group: Group) -> bytes:
    """Download a group's jacket from the first chart that still has it.

    Args:
        run: Run state.
        group: The charts sharing the jacket.

    Returns:
        bytes: The jacket PNG.
    """
    problems: list[str] = []
    for chart in group.charts:
        key = f"{chart.storage_owner}/{chart.chart_id}/{group.jacket}"
        try:
            stored = await run.storage.get(key)
        except STORAGE_ERRORS as error:
            problems.append(f"{key}: {error!r}")
            continue
        if stored is not None:
            run.stats.downloaded += len(stored[0])
            return stored[0]
        problems.append(f"{key}: missing")
    raise ChartFailure("jacket unavailable", "; ".join(problems))


async def render_group(run: Run, jacket: bytes) -> tuple[bytes, bytes]:
    """Render a jacket's backgrounds in the process pool.

    Args:
        run: Run state.
        jacket: The jacket PNG.

    Returns:
        tuple[bytes, bytes]: The v1 and v3 background PNGs.
    """
    pool = run.processes
    try:
        return await asyncio.get_running_loop().run_in_executor(pool, render, jacket)
    except BrokenProcessPool:
        if run.processes is pool:
            run.processes = rendering_pool(run.workers)
            pool.shutdown(wait=False, cancel_futures=True)
        raise ChartFailure("render failed", "the rendering process crashed") from None
    except Exception as error:
        raise ChartFailure("render failed", repr(error)) from None


async def discard(run: Run, keys: list[str]) -> None:
    """Delete files no row uses any more, counting the ones that stay behind.

    Args:
        run: Run state.
        keys: Object keys.
    """
    if not keys:
        return
    try:
        await run.storage.delete_keys(keys)
    except STORAGE_ERRORS as error:
        run.stats.leftovers += len(keys)
        print(f"[LEFTOVER] {', '.join(keys)}: {error!r}", flush=True)


async def store(run: Run, jacket: str, chart: StoredChart, v1: bytes, v3: bytes) -> str | None:
    """Upload a chart's new backgrounds, point it at them and delete the old ones.

    Args:
        run: Run state.
        jacket: Hash of the jacket they were rendered from.
        chart: The chart.
        v1: New v1 background PNG.
        v3: New v3 background PNG.

    Returns:
        str | None: Why the chart was skipped, or None when it has the new backgrounds.
    """
    v1_hash, v3_hash = sha1(v1), sha1(v3)
    if (chart.v1, chart.v3) == (v1_hash, v3_hash):
        run.stats.current += 1
        return None
    prefix = f"{chart.storage_owner}/{chart.chart_id}/"
    uploads = [
        (prefix + digest, data, "image/png")
        for digest, data, old in ((v1_hash, v1, chart.v1), (v3_hash, v3, chart.v3))
        if digest != old
    ]
    try:
        await run.storage.put_many(uploads)
    except STORAGE_ERRORS as error:
        raise ChartFailure("upload failed", repr(error)) from None
    run.stats.uploaded += sum(len(data) for _, data, _ in uploads)
    try:
        async with run.database.connection() as connection:
            row = await connection.fetchrow(
                UPDATE_QUERY, chart.chart_id, v1_hash, v3_hash, jacket, chart.v1, chart.v3
            )
            now = row if row is not None else await connection.fetchrow(FILES_QUERY, chart.chart_id)
    except DATABASE_ERRORS as error:
        raise ChartFailure(
            "database update failed", f"{error!r}, uploaded files were kept"
        ) from None
    used = {value for value in now.values() if value} if now is not None else set()
    if row is not None:
        await discard(run, [prefix + old for old in {chart.v1, chart.v3} if old not in used])
        run.stats.updated += 1
        return None
    await discard(run, [key for key, _, _ in uploads if key.removeprefix(prefix) not in used])
    return "chart purged meanwhile" if now is None else "jacket or backgrounds changed meanwhile"


async def handle(run: Run, group: Group) -> None:
    """Render one jacket and give every chart using it the new backgrounds.

    Args:
        run: Run state.
        group: The charts sharing the jacket.
    """
    try:
        v1, v3 = await render_group(run, await download_jacket(run, group))
        run.stats.rendered += 1
    except ChartFailure as failure:
        run.stats.failed[failure.reason] += len(group.charts)
        run.stats.done += len(group.charts)
        print(f"[FAILED] jacket {group.jacket}: {failure}", flush=True)
        return
    for chart in group.charts:
        try:
            skipped = await store(run, group.jacket, chart, v1, v3)
        except ChartFailure as failure:
            run.stats.failed[failure.reason] += 1
            print(f"[FAILED] {chart.chart_id}: {failure}", flush=True)
        else:
            if skipped is None:
                run.progress.write(chart.chart_id + "\n")
                run.progress.flush()
            else:
                run.stats.skipped[skipped] += 1
                print(f"[SKIPPED] {chart.chart_id}: {skipped}", flush=True)
        run.stats.done += 1


def format_duration(seconds: float) -> str:
    """Format a duration as hours, minutes and seconds.

    Args:
        seconds: Duration in seconds.

    Returns:
        str: Text like ``1:02:03``.
    """
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}"


def progress_text(stats: Stats) -> str:
    """Describe how far a run is.

    Args:
        stats: Counters.

    Returns:
        str: One progress line.
    """
    elapsed = max(time.monotonic() - stats.started, 1e-6)
    rate = stats.done / elapsed
    eta = format_duration((stats.charts - stats.done) / rate) if rate > 0 else "?"
    return (
        f"  {stats.done}/{stats.charts} charts, {stats.rendered}/{stats.groups} jackets  "
        f"{stats.updated} updated  {sum(stats.failed.values())} failed  "
        f"{sum(stats.skipped.values())} skipped  {rate:.2f}/s  "
        f"up {format_bytes(stats.uploaded)}  ETA {eta}"
    )


async def report(stats: Stats) -> None:
    """Print the progress line every few seconds.

    Args:
        stats: Counters.
    """
    while True:
        await asyncio.sleep(PROGRESS_SECONDS)
        print(progress_text(stats), flush=True)


def print_summary(stats: Stats, progress: Path) -> None:
    """Print the outcome of an --apply run.

    Args:
        stats: Counters.
        progress: Progress file.
    """
    elapsed = max(time.monotonic() - stats.started, 1e-6)
    print("\nSummary:")
    print(f"  updated           {stats.updated:>8}")
    print(f"  already current   {stats.current:>8}")
    for title, counts in (("failed", stats.failed), ("skipped", stats.skipped)):
        print(f"  {title:<17} {sum(counts.values()):>8}")
        for reason, count in sorted(counts.items()):
            print(f"    {reason:<38} {count:>6}")
    print(f"  not done          {max(stats.charts - stats.done, 0):>8}")
    print(f"  jackets rendered  {stats.rendered:>8} of {stats.groups}")
    if stats.leftovers:
        print(f"  old files left    {stats.leftovers:>8} (clean_orphans removes them)")
    print(f"  downloaded {format_bytes(stats.downloaded)}, uploaded {format_bytes(stats.uploaded)}")
    print(f"  elapsed    {format_duration(elapsed)} ({stats.done / elapsed:.2f} charts/s)")
    print(f"  finished charts are listed in {progress}, re-runs skip them", flush=True)


async def apply(run: Run, groups: list[Group], concurrency: int) -> None:
    """Process every group, a few at a time.

    Args:
        run: Run state.
        groups: The groups.
        concurrency: Groups in flight at once.
    """
    pending: Iterator[Group] = iter(groups)

    async def worker() -> None:
        """Process groups until none are left."""
        for group in pending:
            await handle(run, group)

    reporter = asyncio.create_task(report(run.stats))
    try:
        await asyncio.gather(*(worker() for _ in range(concurrency)))
    finally:
        reporter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reporter


async def run_script(args: argparse.Namespace) -> None:
    """Find the charts and optionally give them new backgrounds.

    Args:
        args: Parsed command line.
    """
    config: Config = read_config(args.config)
    print(f"Database {config.database.database}, bucket {config.storage.bucket}")
    commit = installed_commit()
    if commit != LIBRARY_COMMIT:
        message = (
            f"{LIBRARY} is at {commit or 'an unknown version'}, not {LIBRARY_COMMIT}. Install it "
            f"with: python -m pip install --force-reinstall --no-deps {LIBRARY_SOURCE}"
        )
        if args.apply:
            raise SystemExit(message)
        print(f"WARNING: {message}")
    progress_path = Path(args.progress)
    finished = read_progress(progress_path)
    database = Database()
    await database.open(small_pool(config.database))
    storage = Storage(config.storage)
    try:
        groups = await load_groups(database, args.before, finished)
        charts = [chart for group in groups for chart in group.charts]
        deleted = sum(chart.deleted for chart in charts)
        print(
            f"{len(charts)} chart(s) created before {args.before.isoformat()} to update "
            f"({deleted} soft-deleted), {len(groups)} distinct jacket(s) to render; "
            f"{len(finished)} finished by an earlier run per {progress_path}."
        )
        if not args.apply:
            for group in groups[:SHOWN_ROWS]:
                print(f"  jacket {group.jacket}: {', '.join(c.chart_id for c in group.charts)}")
            print("Dry run, nothing was rendered or changed. Re-run with --apply.")
            return
        if not groups:
            return
        await storage.open()
        progress_path.parent.mkdir(parents=True, exist_ok=True)
        print(
            f"Rendering with {args.workers} process(es), {args.concurrency} jacket(s) in flight...",
            flush=True,
        )
        with progress_path.open("a", encoding="utf-8") as progress:
            run = Run(
                database,
                storage,
                args.workers,
                rendering_pool(args.workers),
                progress,
                Stats(len(groups), len(charts)),
            )
            try:
                await apply(run, groups, args.concurrency)
            finally:
                run.processes.shutdown(wait=False, cancel_futures=True)
                print_summary(run.stats, progress_path)
        failed = sum(run.stats.failed.values())
        if failed:
            raise SystemExit(f"{failed} chart(s) failed, see [FAILED] above; a re-run retries them")
    except DATABASE_ERRORS as error:
        raise SystemExit(f"database error: {error!r}") from None
    finally:
        await storage.close()
        await database.close()


def main() -> None:
    """Parse the command line and regenerate the backgrounds."""
    parser = argparse.ArgumentParser(
        description=(
            "Render the generated v1 and v3 backgrounds again from the stored jacket of every "
            "chart created before the cutoff, soft-deleted ones included, upload them, point the "
            "chart at them and delete the old ones. Renders each distinct jacket once. Safe to "
            "run while the API is up and to run again. Dry run by default."
        )
    )
    add_config_argument(parser)
    parser.add_argument("--apply", action="store_true", help="render and store the backgrounds")
    parser.add_argument(
        "--before",
        type=datetime.fromisoformat,
        default=datetime.fromisoformat(CUTOFF),
        help=f"charts created before this ISO time get new backgrounds (default: {CUTOFF})",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=os.cpu_count() or 1,
        help="rendering processes (default: CPU count)",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        help="jackets downloading, rendering or uploading at once (default: twice --workers)",
    )
    parser.add_argument(
        "--progress",
        default=PROGRESS_FILE,
        help=f"file listing finished charts, which re-runs skip (default: {PROGRESS_FILE})",
    )
    args = parser.parse_args()
    if args.before.tzinfo is None:
        parser.error("--before needs a time zone, like 2026-11-30T06:51:50Z")
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    args.concurrency = args.concurrency or args.workers * 2
    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    asyncio.run(run_script(args))


if __name__ == "__main__":
    main()
