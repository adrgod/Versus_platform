"""Runs Lookup MusicBrainz and Enrich Data with AI in a background thread.

Both kinds of job share one lock (both write to the same SQLite file): "musicbrainz"
(Lookup MusicBrainz, services.enrichment) and "notes" (Enrich Data with AI,
services.insights: liner notes, lyrics, extraction by the local model).
"""
import threading
from dataclasses import dataclass, field

from django.db import connection
from django.utils import timezone

from versus_site.update import admission

from .services import allmusic, discogs, fill_missing, insights, metal_archives
from .services.enrichment import EnrichmentStats, enrich_library


@dataclass
class BackgroundJob:
    kind: str
    options: dict = field(default_factory=dict)
    running: bool = True
    started: object = field(default_factory=timezone.now)
    finished: object = None
    error: str = ""
    stop_requested: bool = False
    stats: object = None

    @property
    def label(self):
        return JOB_LABELS.get(self.kind, self.kind)


# The names used for these actions everywhere in the app.
JOB_LABELS = {
    "musicbrainz": "Lookup MusicBrainz",
    "notes": "Enrich Data with AI",
    "fill": "Fill in Missing Data",
    "metal": "Lookup MetalArchives",
    "discogs": "Lookup Discogs",
    "allmusic": "Lookup AllMusic",
}
RUNNERS = {
    "musicbrainz": (enrich_library, EnrichmentStats),
    "notes": (insights.run, insights.InsightStats),
    "fill": (fill_missing.run, fill_missing.FillStats),
    "metal": (metal_archives.run, metal_archives.MetalStats),
    "discogs": (discogs.run, discogs.DiscogsStats),
    "allmusic": (allmusic.run, allmusic.AllMusicStats),
}
_lock = threading.Lock()
_jobs = {}


def get_job(kind="musicbrainz"):
    return _jobs.get(kind)


def running_job():
    return next((job for job in _jobs.values() if job.running), None)


def _worker(job, gate=None):
    runner, _ = RUNNERS[job.kind]
    try:
        def progress(stats):
            job.stats = stats
        job.stats = runner(progress=progress, should_stop=lambda: job.stop_requested, **job.options)
    except Exception as error:  # reported on the page instead of lost in a thread
        job.error = str(error)
    finally:
        job.running = False
        job.finished = timezone.now()
        _lock.release()
        admission.release(gate)
        connection.close()


def start_job(kind, **options):
    """Start a run; False when any job is already going."""
    if not _lock.acquire(blocking=False):
        return False
    gate = None
    try:
        # The worker owns this update-gate admission for its whole lifetime.
        gate = admission.acquire()
        job = BackgroundJob(kind=kind, options=options, stats=RUNNERS[kind][1]())
        thread = threading.Thread(target=_worker, args=(job, gate), name=f"{kind}-lookup", daemon=True)
        thread.start()
        _jobs[kind] = job
    except BaseException:
        _lock.release()
        admission.release(gate)
        raise
    return True


def start_enrichment(refresh=False, artist_ids=None, album_ids=None):
    return start_job("musicbrainz", refresh=refresh, artist_ids=artist_ids, album_ids=album_ids)


def stop_job(kind):
    job = _jobs.get(kind)
    if job and job.running:
        job.stop_requested = True
        return True
    return False
