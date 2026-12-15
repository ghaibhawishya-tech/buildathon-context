"""Single-worker queue for the owner's link-to-YouTube jobs."""

import hashlib
import json
import logging
import os
import re
import shutil
import time
import uuid

from engine import rank
from media import probe, render, source_levels
from sources import MAX_BYTES, approved_source, fetch
from speech import local_transcribe
from youtube_upload import upload

LOG = logging.getLogger(__name__)
JOB_ID = re.compile(r"[a-f0-9]{32}")


def host_set(name):
    return set(os.getenv(name, "").lower().replace(",", " ").split())


def credential_binding(refresh):
    return hashlib.sha256(refresh.encode()).hexdigest()


class Automation:
    def __init__(self, db, data, token, render_slots):
        self.db = db
        self.data = data
        self.token = token
        self.render_slots = render_slots
        self.root = data / "automation"
        with db() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS automations(
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, created REAL NOT NULL,
                    title TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL,
                    options TEXT NOT NULL, input_rows TEXT, reactions TEXT
                );
                CREATE TABLE IF NOT EXISTS automation_clips(
                    job TEXT NOT NULL, position INTEGER NOT NULL, clip TEXT NOT NULL,
                    filename TEXT NOT NULL, session TEXT, video TEXT,
                    PRIMARY KEY(job,position)
                );
            """)

    @staticmethod
    def capabilities():
        return {
            "enabled": bool(os.getenv("AFTERTONE_OWNER_PASSWORD")),
            "recording": bool(host_set("AFTERTONE_SOURCE_HOSTS")),
            "live": bool(host_set("AFTERTONE_LIVE_HOSTS")),
            "live_chat": bool(os.getenv("AFTERTONE_YOUTUBE_CHAT_API_KEY")),
        }

    def create(self, owner, form, rows, reactions, target):
        job = form.get("request_id") or uuid.uuid4().hex
        if not JOB_ID.fullmatch(job):
            raise ValueError("Invalid automation request ID.")
        kind = form.get("source_kind", "recording")
        if kind not in ("recording", "live"):
            raise ValueError("Choose a recording or live HLS.")
        hosts = host_set(
            "AFTERTONE_LIVE_HOSTS" if kind == "live" else "AFTERTONE_SOURCE_HOSTS"
        )
        link = form.get("link", "").strip()
        if len(link) > 4096:
            raise ValueError("Use a source URL under 4,096 characters.")
        approved_source(link, hosts)
        if form.get("rights") != "on":
            raise ValueError(
                "Confirm that you have permission to clip and reuse the source."
            )
        framing = form.get("framing", "speaker")
        if framing not in ("speaker", "gameplay", "fit"):
            raise ValueError("Choose a supported portrait layout.")
        language = form.get("language", "en-IN")
        if language not in ("en-IN", "hi-IN"):
            raise ValueError("Choose English or Hindi for offline transcription.")
        minutes = form.get("capture_minutes", "10")
        if not re.fullmatch(r"[0-9]{1,2}", minutes) or not 3 <= int(minutes) <= 15:
            raise ValueError("Choose a live capture from 3 to 15 minutes.")
        chat_id = form.get("chat_video_id", "").strip()
        delay = form.get("chat_delay", "0")
        if not re.fullmatch(r"[0-9]{1,2}", delay) or int(delay) > 90:
            raise ValueError("Choose a chat delay from 0 to 90 seconds.")
        if chat_id and (
            kind != "live"
            or not re.fullmatch(r"[A-Za-z0-9_-]{11}", chat_id)
            or not os.getenv("AFTERTONE_YOUTUBE_CHAT_API_KEY")
        ):
            raise ValueError(
                "Live chat requires live HLS, an active YouTube video ID and a server API key."
            )
        if kind == "live" and (rows is not None or reactions is not None):
            raise ValueError(
                "A live capture generates fresh captions and chat timestamps."
            )
        if kind == "live":
            from live_capture import checked_live_url

            checked_live_url(link, hosts)
        visibility = form.get("visibility", "")
        title = " ".join(form.get("title_prefix", "").split())
        description = form.get("description", "").strip()
        audience = form.get("audience")
        upload_enabled = form.get("publish") == "on"
        if upload_enabled and (
            visibility not in ("private", "unlisted", "public")
            or audience not in ("general", "kids")
            or not 1 <= len(title) <= 96
            or len(description.encode()) > 4500
            or any(c in title + description for c in "<>")
        ):
            raise ValueError(
                "Set a title prefix (1–96 characters), audience and visibility. Use up to 4,500 UTF-8 bytes for the description. Angle brackets are unsupported."
            )

        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute(
                "SELECT 1 FROM automations WHERE id=? AND owner=?", (job, owner)
            ).fetchone():
                return job
            if c.execute(
                "SELECT 1 FROM automations WHERE status IN ('Queued','Running')"
            ).fetchone():
                raise ValueError(
                    "One automation is already active. Try again when it finishes."
                )
            self.check_storage()
            binding = destination = None
            if upload_enabled:
                row = c.execute(
                    """SELECT refresh, channel_id, title FROM channels
                    JOIN channel_destinations USING(owner) WHERE owner=?""",
                    (owner,),
                ).fetchone()
                if not row or row["channel_id"] != form.get("channel_id"):
                    raise ValueError(
                        "Connect your YouTube channel and confirm the displayed destination."
                    )
                binding = credential_binding(row["refresh"])
                destination = {"id": row["channel_id"], "title": row["title"]}
            options = {
                "link": link,
                "kind": kind,
                "framing": framing,
                "language": language,
                "minutes": int(minutes),
                "chat_id": chat_id,
                "chat_delay": int(delay),
                "target": target,
                "title": title,
                "description": description,
                "audience": audience,
                "visibility": visibility,
                "binding": binding,
                "destination": destination,
            }
            c.execute(
                "INSERT INTO automations VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    job,
                    owner,
                    time.time(),
                    title[:96] or "Automatic clips",
                    "Queued",
                    "Waiting for the worker",
                    json.dumps(options),
                    json.dumps(rows) if rows is not None else None,
                    json.dumps(reactions) if reactions is not None else None,
                ),
            )
        return job

    def check_storage(self):
        limit = int(os.getenv("AFTERTONE_AUTOMATION_BUDGET_MB", "4096")) * 1024**2
        used = sum(p.stat().st_size for p in self.root.glob("*/*") if p.is_file())
        reserve = MAX_BYTES + 512 * 1024**2
        if used + reserve > limit or shutil.disk_usage(self.data).free < reserve:
            raise ValueError(
                "Automation storage is full. Remove an old job or increase worker storage."
            )

    def list(self, owner):
        with self.db() as c:
            jobs = c.execute(
                "SELECT id,created,title,status,detail,options FROM automations WHERE owner=? ORDER BY created DESC",
                (owner,),
            ).fetchall()
            result = []
            for job in jobs:
                record = {
                    k: job[k] for k in ("id", "created", "title", "status", "detail")
                }
                options = json.loads(job["options"])
                record["visibility"] = (
                    options["visibility"] if options["binding"] else None
                )
                record["destination"] = options.get("destination")
                record["clips"] = []
                for item in c.execute(
                    "SELECT position,clip,video FROM automation_clips WHERE job=? ORDER BY position",
                    (job["id"],),
                ):
                    clip = json.loads(item["clip"])
                    record["clips"].append(
                        {
                            "position": item["position"],
                            "title": clip["title"],
                            "start": clip["start"],
                            "end": clip["end"],
                            "video": item["video"],
                            "reason": clip["reasons"][0],
                        }
                    )
                result.append(record)
        return result

    def clip_path(self, owner, job, position):
        with self.db() as c:
            item = c.execute(
                """SELECT filename FROM automation_clips AS clip
                JOIN automations AS job ON job.id=clip.job
                WHERE job.owner=? AND job.id=? AND clip.position=?""",
                (owner, job, position),
            ).fetchone()
        if item:
            path = self.root / job / item["filename"]
            if path.is_file():
                return path
        return None

    def retry(self, owner, job):
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            if c.execute(
                "SELECT 1 FROM automations WHERE status IN ('Queued','Running')"
            ).fetchone():
                raise ValueError("Wait for the active automation before retrying.")
            if not c.execute(
                "UPDATE automations SET status='Queued',detail='Waiting to resume' WHERE id=? AND owner=? AND status='Failed'",
                (job, owner),
            ).rowcount:
                raise ValueError("Only failed jobs can be retried.")

    def delete(self, owner, job):
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT status FROM automations WHERE id=? AND owner=?", (job, owner)
            ).fetchone()
            if not row or row["status"] == "Running":
                raise ValueError("Only queued or finished jobs can be removed.")
            directory = self.root / job
            if directory.is_dir():
                shutil.rmtree(directory)
            c.execute("DELETE FROM automation_clips WHERE job=?", (job,))
            c.execute("DELETE FROM automations WHERE id=?", (job,))

    def progress(self, job, detail, status="Running"):
        with self.db() as c:
            c.execute(
                "UPDATE automations SET status=?,detail=? WHERE id=?",
                (status, detail, job),
            )

    def prepare(self, row, opts, directory, progress):
        job = row["id"]
        directory.mkdir(parents=True, exist_ok=True)
        for prefix in ("render-", "capture-"):
            for scratch in directory.glob(prefix + "*"):
                if scratch.is_dir():
                    shutil.rmtree(scratch)
        self.check_storage()
        source = directory / "source"
        title = row["title"]
        reactions = json.loads(row["reactions"] or "[]")
        if not source.exists():
            part = directory / "source.part"
            part.unlink(missing_ok=True)
            try:
                if opts["kind"] == "live":
                    from live_capture import capture_live

                    progress("Waiting for the live feed")
                    reactions = (
                        capture_live(
                            opts["link"],
                            part,
                            minutes=opts["minutes"],
                            hosts=host_set("AFTERTONE_LIVE_HOSTS"),
                            progress=progress,
                            chat_video_id=opts["chat_id"] or None,
                            chat_api_key=os.getenv("AFTERTONE_YOUTUBE_CHAT_API_KEY"),
                            chat_delay=opts["chat_delay"],
                        )
                        or []
                    )
                    title = opts["title"] or "Live highlights"
                else:
                    progress("Reading the linked recording")
                    name = fetch(
                        opts["link"],
                        part,
                        allowed_hosts=host_set("AFTERTONE_SOURCE_HOSTS"),
                    )
                    title = opts["title"] or name
                with self.db() as c:
                    c.execute(
                        "UPDATE automations SET title=?, reactions=? WHERE id=?",
                        (title, json.dumps(reactions), job),
                    )
                part.replace(source)
            finally:
                part.unlink(missing_ok=True)

        duration, _ = probe(source)
        if duration > 3 * 3600:
            raise ValueError(
                "Use a recording of three hours or less. Split longer originals at the source."
            )
        if duration < opts["target"]:
            raise ValueError(f"Choose a source at least {opts['target']} seconds long.")
        rows = json.loads(row["input_rows"]) if row["input_rows"] is not None else None
        if rows is None:
            rows = local_transcribe(
                source, duration, opts["language"], progress, self.data / "models"
            )
        rows = [
            [max(0, a), min(b, duration), text]
            for a, b, text in rows
            if a < duration and b > max(0, a)
        ]
        if not rows:
            raise ValueError("No usable speech or subtitles were found.")
        progress("Ranking distinct moments")
        clips = rank(
            sorted(rows),
            {},
            source_levels(source),
            opts["target"],
            duration,
            reactions,
            distinct=True,
        )
        if not clips:
            raise ValueError("No captioned passage has enough speech for a short.")
        rendered = []
        for position, clip in enumerate(clips, 1):
            progress(f"Rendering vertical clip {position} of {len(clips)}")
            with self.render_slots:
                path = render(
                    source, clip, directory, framing=opts["framing"], opening_hook=True
                )
            rendered.append((job, position, json.dumps(clip), path.name))
        opts["link"] = ""
        with self.db() as c:
            c.executemany(
                "INSERT INTO automation_clips(job,position,clip,filename) VALUES(?,?,?,?)",
                rendered,
            )
            c.execute(
                "UPDATE automations SET options=?, input_rows=NULL, reactions=NULL WHERE id=?",
                (json.dumps(opts), job),
            )

    def run_job(self, row):
        job = row["id"]
        opts = json.loads(row["options"])
        directory = self.root / job

        def progress(message):
            self.progress(job, message)

        if opts["link"]:
            self.prepare(row, opts, directory, progress)
        (directory / "source").unlink(missing_ok=True)
        with self.db() as c:
            clips = c.execute(
                "SELECT * FROM automation_clips WHERE job=? ORDER BY position", (job,)
            ).fetchall()
        if opts["binding"]:
            for item in clips:
                if item["video"]:
                    continue
                position = item["position"]
                progress(f"Uploading clip {position} of {len(clips)}")
                with self.db() as c:
                    channel = c.execute(
                        "SELECT refresh FROM channels WHERE owner=?", (row["owner"],)
                    ).fetchone()
                if (
                    not channel
                    or credential_binding(channel["refresh"]) != opts["binding"]
                ):
                    raise ValueError(
                        "The channel connection changed. Review existing uploads before starting a new job."
                    )
                token = self.token(
                    refresh_token=channel["refresh"], grant_type="refresh_token"
                )["access_token"]

                def save_session(location, position=position):
                    with self.db() as c:
                        c.execute(
                            "UPDATE automation_clips SET session=? WHERE job=? AND position=?",
                            (location, job, position),
                        )

                metadata = {
                    "snippet": {
                        "title": f"{opts['title']} {position}",
                        "description": opts["description"],
                    },
                    "status": {
                        "privacyStatus": opts["visibility"],
                        "selfDeclaredMadeForKids": opts["audience"] == "kids",
                    },
                }
                video = upload(
                    directory / item["filename"],
                    metadata,
                    token,
                    item["session"],
                    save_session,
                )
                with self.db() as c:
                    c.execute(
                        "UPDATE automation_clips SET video=?,session=NULL WHERE job=? AND position=?",
                        (video, job, position),
                    )
        self.progress(
            job,
            f"{len(clips)} of 5 clips " + ("uploaded" if opts["binding"] else "ready"),
            "Complete",
        )

    def run_one(self):
        with self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT * FROM automations WHERE status='Queued' ORDER BY created LIMIT 1"
            ).fetchone()
            if row:
                c.execute(
                    "UPDATE automations SET status='Running' WHERE id=?", (row["id"],)
                )
        if not row:
            return False
        try:
            self.run_job(row)
        except ValueError as error:
            self.progress(row["id"], str(error)[:240], "Failed")
        except Exception as error:  # noqa: BLE001 - isolate a failed job from the worker
            LOG.error("Automation %s failed with %s", row["id"], type(error).__name__)
            self.progress(
                row["id"],
                "The worker could not finish. Check the source or credentials and retry.",
                "Failed",
            )
        return True

    def worker(self):
        with self.db() as c:
            c.execute(
                "UPDATE automations SET status='Queued',detail='Resuming after a restart' WHERE status='Running'"
            )
        while True:
            try:
                if self.run_one():
                    continue
            except Exception as error:  # noqa: BLE001 - keep the queue alive on transient DB failures
                LOG.error("Automation worker error: %s", type(error).__name__)
            time.sleep(2)
