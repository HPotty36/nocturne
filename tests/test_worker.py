import contextlib
import functools
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import helpers  # puts scripts/ on sys.path
from helpers import SITE, FakeAI, make_jpeg
import curator
import photolib
import queue_items
import worker
from fake_github import FakeGitHub
from github_api import GitHub, GitHubError, dump_json
from worker import Worker

R = "HPotty36/nocturne"
NOW = datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc)
UPLOADED = NOW - timedelta(seconds=400)  # old enough for both workers: GitHub takes at once, the PC after PC_WAIT_SECONDS


def failing(message):
    """A drafter that gives up with `message`, as curator.claude_draft does when the Claude API cannot answer."""
    def drafter(image, data, grayscale, *, model=None):
        raise curator.CuratorError(message)
    return drafter


class FakeClaude:
    """Stands in for curator.claude_draft: notes the model it is asked for and answers as Claude would, naming the
    model that really answered (`answered_by`, which may be a fallback), or gives up with `fail`."""

    def __init__(self, fail=None, answered_by="claude-opus-5-5"):
        self.fail, self.answered_by, self.asked = fail, answered_by, []

    def __call__(self, image, data, grayscale, *, model=None):
        self.asked.append(model)
        if self.fail:
            raise curator.CuratorError(self.fail)
        return {"room": "night", "title": "클로드 초안", "alt": "클로드 설명", "title_en": "Claude draft",
                "alt_en": "A description by Claude", "confidence": 0.9, "model": self.answered_by}


def busy():
    """The CuratorError curator.claude_draft gives when Claude is too busy to answer (a rate limit, an overload)."""
    return curator.CuratorError(curator.CLAUDE_BUSY, busy=True)


class Picky(FakeClaude):
    """A FakeClaude that gives up for the photos named in `fails` (name -> a message or a CuratorError), the first
    `times` times it is asked for each (None: every time), and answers for the rest."""

    def __init__(self, fails, times=None):
        super().__init__()
        self.fails, self.times, self.failed = fails, times, {}

    def __call__(self, image, data, grayscale, *, model=None):
        name = Path(image).stem
        if name in self.fails and (self.times is None or self.failed.get(name, 0) < self.times):
            self.asked.append(model)
            self.failed[name] = self.failed.get(name, 0) + 1
            fail = self.fails[name]
            raise fail if isinstance(fail, curator.CuratorError) else curator.CuratorError(fail)
        return super().__call__(image, data, grayscale, model=model)


class UploadingClaude(FakeClaude):
    """A FakeClaude during whose first `uploads` calls a new photo lands in the queue (`upload(n)` puts it there), as
    when the admin page commits a batch one photo at a time while the Claude pass runs."""

    def __init__(self, upload, uploads):
        super().__init__()
        self.upload, self.uploads = upload, uploads

    def __call__(self, image, data, grayscale, *, model=None):
        if len(self.asked) < self.uploads:
            self.upload(len(self.asked))
        return super().__call__(image, data, grayscale, model=model)


def recording(seen):
    """A drafter that notes what it was given (reading the image file while it exists) before FakeAI answers."""
    def drafter(image, data, grayscale, *, model=None):
        seen.append({"dir": Path(image).parent, "image": Path(image).read_bytes(), "grayscale": grayscale, "model": model,
                     "rooms": [room["id"] for room in data["rooms"]]})
        return FakeAI()(image, data, grayscale, model=model)
    return drafter


class FakeRepo:
    """setUp shared with test_pc_helper: a fake GitHub holding SITE (photos.json and its thumbnails) and a PC worker
    that drafts with FakeAI. The fake is filled in-process, so setUp sends no HTTP request."""

    def setUp(self):
        self.fake = FakeGitHub(); self.fake.start(); self.addCleanup(self.fake.stop)
        self.tmp = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, self.tmp, True)
        files = {"src/photos.json": photolib.dumps_data(SITE).encode("utf-8")}
        for room in SITE["rooms"]:
            for photo in room["photos"]:
                files[f"photos/thumb/{photo['file']}.jpg"] = self.jpeg((300, 200))
        self.fake.put_files(R, files)
        self.full_bytes, self.thumb_bytes = {}, {}
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.w = Worker(GitHub("test-token", api=self.fake.url), by="pc", model="gemma4:12b-it-qat", workdir=self.work,
                        drafter=FakeAI(), now_fn=lambda: NOW)

    def jpeg(self, size, color=(200, 40, 40)):
        return make_jpeg(self.tmp / "made.jpg", size, color).read_bytes()

    def put_item(self, name, **kw):
        """queue/<name>/ as the admin page uploads it: full.jpg, thumb.jpg and item.json in one commit.
        Uploaded at UPLOADED unless `uploaded_at` says otherwise, so either worker may take it."""
        item = {**queue_items.new_item(name, kind="new", grayscale=False, now=UPLOADED), **kw}
        shade = sum(name.encode()) % 200
        self.full_bytes[name] = self.jpeg((600, 400), (shade, 90, 40))
        self.thumb_bytes[name] = self.jpeg((300, 200), (shade, 90, 40))
        self.fake.put_files(R, {f"queue/{name}/full.jpg": self.full_bytes[name], f"queue/{name}/thumb.jpg": self.thumb_bytes[name],
                                f"queue/{name}/item.json": dump_json(item).encode("utf-8")})

    def photos(self): return json.loads(self.fake.read_file(R, "src/photos.json"))

    def item(self, name): return json.loads(self.fake.read_file(R, f"queue/{name}/item.json"))

    def messages(self, count):
        """The last `count` commit messages on main, newest first."""
        gh = GitHub("test-token", api=self.fake.url)
        sha, out = gh._json("GET", f"/repos/{R}/git/ref/heads/main")["object"]["sha"], []
        for _ in range(count):
            commit = gh._json("GET", f"/repos/{R}/git/commits/{sha}")
            out.append(commit["message"])
            sha = commit["parents"][0]["sha"]
        return out

    def queue_files(self, name): return sorted(k for k in self.fake.files(R) if k.startswith(f"queue/{name}/"))

    def as_github(self):
        """Make the worker the GitHub e4b pass (an AI failure there is recorded as failed, not handed on)."""
        self.w.by, self.w.model = "github", "gemma4:e4b-it-qat"


class WorkerTests(FakeRepo, unittest.TestCase):
    def test_publish_one_commit(self):
        self.put_item("a", date="2025.11.30")
        before = self.fake.commits(R)
        self.assertEqual(self.w.process("a"), "published")
        self.assertEqual(self.fake.commits(R), before + 2)                 # 맡음 + 게시
        _, p = photolib.find_photo(self.photos(), "a")
        self.assertEqual((p["title"], p["date"], p["ai"]),
                         ("초안", "2025.11.30", {"model": "gemma4:12b-it-qat", "fields": ["title", "alt", "title_en", "alt_en"], "confidence": 0.95}))
        self.assertEqual((p["title_en"], p["alt_en"]), ("Draft", "A draft description"))
        self.assertEqual(self.fake.read_file(R, "photos/full/a.jpg"), self.full_bytes["a"])
        self.assertEqual([k for k in self.fake.files(R) if k.startswith("queue/a")], [])
    def test_low_confidence_still_published(self):
        self.put_item("a"); self.w.drafter = FakeAI(confidence=0.61)
        self.assertEqual(self.w.process("a"), "published")
        self.assertEqual(photolib.find_photo(self.photos(), "a")[1]["ai"]["confidence"], 0.61)
    def test_failure_recorded(self):
        self.as_github(); self.put_item("a"); self.w.drafter = FakeAI(fail=True)
        self.assertEqual(self.w.process("a"), "failed")
        it = json.loads(self.fake.read_file(R, "queue/a/item.json"))
        self.assertEqual(it["status"], "failed"); self.assertIn("Ollama가 꺼져", it["error"])
    def test_claim_conflict_skips(self):
        self.put_item("a")
        real = self.w.gh.put_json
        def racing(repo, path, data, **kw):
            self.fake.put_file(R, path, json.dumps({**data, "status": "github", "by": "github"}).encode())
            return real(repo, path, data, **kw)
        self.w.gh.put_json = racing
        self.assertEqual(self.w.process("a"), "skipped")
        self.assertEqual(self.w.drafter.calls, 0)
    def test_pc_waits_five_minutes_github_does_not(self):
        self.put_item("a", uploaded_at=queue_items.iso(NOW - timedelta(seconds=299)))
        self.put_item("b", uploaded_at=queue_items.iso(NOW - timedelta(seconds=300)))
        self.put_item("c", uploaded_at=queue_items.iso(NOW))
        self.assertEqual(self.w.takeable(), ["b"])
        self.w.by = "github"
        self.assertEqual(self.w.takeable(), ["b", "a", "c"])
    def test_redraft(self):
        self.fake.put_file(R, "queue/redraft-n1/item.json", json.dumps(queue_items.new_item("redraft-n1", kind="redraft", grayscale=False, now=UPLOADED, file="n1")).encode())
        self.assertEqual(self.w.process("redraft-n1"), "published")
        _, p = photolib.find_photo(self.photos(), "n1")
        self.assertEqual((p["title"], p["title_en"], p["alt_en"], p["ai"]["fields"]),
                         ("초안", "Draft", "A draft description", ["title", "alt", "title_en", "alt_en"]))
    def test_upgrade(self):
        self.assertEqual(self.w.upgrade_one(), ("upgraded", "a2"))
        _, p = photolib.find_photo(self.photos(), "a2")
        self.assertEqual((p["title"], p["ai"]["model"], p["ai"]["confidence"]), ("초안", "gemma4:12b-it-qat", 0.61))
        self.assertNotIn("title_en", p)  # a2's ai.fields name no English text, so the upgrade adds none
        self.assertEqual(p["ai"]["fields"], ["title", "alt"])
        self.assertEqual(photolib.find_photo(self.photos(), "a2")[0]["id"], "river")
        self.assertIsNone(self.w.upgrade_one())
    def test_upgrade_respects_edit_made_meanwhile(self):
        real = self.w.drafter
        def drafter_then_human_edit(*a, **kw):
            d = self.photos(); _, p = photolib.find_photo(d, "a2")
            p["title"] = "내가 고침"; p["ai"]["fields"] = ["alt"]
            self.fake.put_file(R, "src/photos.json", photolib.dumps_data(d).encode())
            return real(*a, **kw)
        self.w.drafter = drafter_then_human_edit
        self.assertEqual(self.w.upgrade_one(), ("upgraded", "a2"))
        _, p = photolib.find_photo(self.photos(), "a2")
        self.assertEqual((p["title"], p["alt"]), ("내가 고침", "초안 설명"))
    def test_upgrade_failure_skips_until_cleared(self):
        self.w.drafter = FakeAI(fail=True)
        self.assertEqual(self.w.upgrade_one(), ("failed", "a2"))
        self.assertIsNone(self.w.upgrade_one())


class PublishTests(FakeRepo, unittest.TestCase):
    """What a published photo looks like, and what the worker does when something changed underneath it."""

    def test_published_entry_files_and_messages(self):
        self.put_item("a", date="2025.11.30", camera="TestCam · f/1.6", grayscale=True)
        seen = []
        self.w.drafter = recording(seen)
        self.assertEqual(self.w.process("a"), "published")
        self.assertEqual(seen, [{"dir": self.work, "image": self.thumb_bytes["a"], "grayscale": True, "model": "gemma4:12b-it-qat",
                                 "rooms": ["river", "night"]}])
        text = self.fake.read_file(R, "src/photos.json").decode("utf-8")
        self.assertEqual(text, photolib.dumps_data(self.photos()))  # canonical form
        night = self.photos()["rooms"][1]["photos"]
        self.assertEqual(json.dumps(night[-1], ensure_ascii=False, separators=(",", ":")),
                         '{"file":"a","title":"초안","alt":"초안 설명","title_en":"Draft","alt_en":"A draft description",'
                         '"date":"2025.11.30","camera":"TestCam · f/1.6",'
                         '"ai":{"model":"gemma4:12b-it-qat","fields":["title","alt","title_en","alt_en"],"confidence":0.95}}')
        self.assertEqual(self.fake.read_file(R, "photos/thumb/a.jpg"), self.thumb_bytes["a"])
        self.assertEqual(self.messages(2), ["사진 게시: 초안", "대기열: a PC가 맡음"])
        self.assertEqual(list(self.work.iterdir()), [])  # the temporary image is gone
    def test_claim_and_publish_commits_are_by_the_noreply_identity(self):
        self.put_item("a")
        self.assertEqual(self.w.process("a"), "published")
        me = {"name": "HPotty36", "email": "112685098+HPotty36@users.noreply.github.com"}
        self.assertEqual([(c["message"], c["author"], c["committer"]) for c in self.fake.last_commits(R, 2)],
                         [("사진 게시: 초안", me, me), ("대기열: a PC가 맡음", me, me)])
    def test_without_date_camera_or_confidence(self):
        self.put_item("a"); self.w.drafter = FakeAI(confidence=None)
        self.assertEqual(self.w.process("a"), "published")
        self.assertEqual(photolib.find_photo(self.photos(), "a")[1],
                         {"file": "a", "title": "초안", "alt": "초안 설명", "title_en": "Draft", "alt_en": "A draft description",
                          "ai": {"model": "gemma4:12b-it-qat", "fields": ["title", "alt", "title_en", "alt_en"]}})
    def test_failure_message_and_files_kept(self):
        self.as_github(); self.put_item("a"); self.w.drafter = FakeAI(fail=True)
        self.assertEqual(self.w.process("a"), "failed")
        self.assertEqual(self.messages(2), ["대기열: a AI 실패", "대기열: a GitHub가 맡음"])
        self.assertEqual((self.item("a")["by"], self.item("a")["claimed_at"]), ("github", "2026-10-06T12:00:00Z"))
        self.assertEqual(self.queue_files("a"), ["queue/a/full.jpg", "queue/a/item.json", "queue/a/thumb.jpg"])
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertEqual(self.w.process("a"), "skipped")  # a failed item waits for a person
    def test_name_already_shown(self):
        self.put_item("a1")  # a1 is on show in the river room
        before, data = self.fake.commits(R), self.fake.read_file(R, "src/photos.json")
        self.assertEqual(self.w.process("a1"), "failed")
        self.assertEqual((self.item("a1")["status"], self.item("a1")["error"]), ("failed", "같은 이름의 사진이 이미 있어요"))
        self.assertEqual(self.fake.commits(R), before + 2)  # 맡음 + 실패, nothing published
        self.assertEqual(self.fake.read_file(R, "src/photos.json"), data)
        self.assertIsNone(self.fake.read_file(R, "photos/full/a1.jpg"))
        self.assertEqual(len(self.queue_files("a1")), 3)
    def test_github_claims_as_github(self):
        self.put_item("a", uploaded_at=queue_items.iso(NOW))  # GitHub takes an upload at once
        self.w.by, self.w.model = "github", "gemma4:e4b-it-qat"
        self.assertEqual(self.w.process("a"), "published")
        self.assertEqual(self.messages(2), ["사진 게시: 초안", "대기열: a GitHub가 맡음"])
        self.assertEqual(photolib.find_photo(self.photos(), "a")[1]["ai"]["model"], "gemma4:e4b-it-qat")
    def test_pc_does_not_take_a_fresh_upload(self):
        self.put_item("a", uploaded_at=queue_items.iso(NOW - timedelta(seconds=299)))  # still GitHub's to take
        before = self.fake.commits(R)
        self.assertEqual(self.w.process("a"), "skipped")
        self.assertEqual((self.fake.commits(R), self.item("a")["status"]), (before, "waiting"))
    def test_gone_item_is_skipped(self):
        self.assertEqual(self.w.process("nope"), "skipped")
    def test_claim_taken_over_while_drafting_publishes_nothing(self):
        # Drafting took longer than STALE_SECONDS, so GitHub claimed the item again; the photo is its to publish now.
        self.put_item("a")
        def overtaken(*a, **kw):
            later = queue_items.claim(self.item("a"), "github", NOW + timedelta(minutes=11))
            self.fake.put_file(R, "queue/a/item.json", dump_json(later).encode("utf-8"))
            return FakeAI()(*a, **kw)
        self.w.drafter = overtaken
        data = self.fake.read_file(R, "src/photos.json")
        self.assertEqual(self.w.process("a"), "skipped")
        self.assertEqual(self.fake.read_file(R, "src/photos.json"), data)
        self.assertEqual((len(self.queue_files("a")), self.item("a")["by"]), (3, "github"))
    def test_item_published_by_the_other_worker_meanwhile(self):
        self.put_item("a")
        def published_meanwhile(*a, **kw):
            self.fake.put_files(R, {f"queue/a/{f}": None for f in ("full.jpg", "thumb.jpg", "item.json")})
            return FakeAI()(*a, **kw)
        self.w.drafter = published_meanwhile
        data = self.fake.read_file(R, "src/photos.json")
        self.assertEqual(self.w.process("a"), "skipped")
        self.assertEqual((self.fake.read_file(R, "src/photos.json"), self.fake.read_file(R, "photos/full/a.jpg")), (data, None))
    def test_redraft_keeps_room_and_confidence(self):
        self.fake.put_file(R, "queue/redraft-a2/item.json", dump_json(queue_items.new_item("redraft-a2", kind="redraft", grayscale=False, now=UPLOADED, file="a2")).encode("utf-8"))
        self.fake.put_file(R, "photos/thumb/a2.jpg", self.jpeg((300, 200), (90, 90, 90)))
        seen = []
        self.w.drafter = recording(seen)
        self.assertEqual(self.w.process("redraft-a2"), "published")
        room, p = photolib.find_photo(self.photos(), "a2")
        self.assertEqual((room["id"], p["title"], p["alt"], p["ai"]), ("river", "초안", "초안 설명",
                                                                       {"model": "gemma4:12b-it-qat", "fields": ["title", "alt", "title_en", "alt_en"], "confidence": 0.61}))
        self.assertEqual((p["title_en"], p["alt_en"]), ("Draft", "A draft description"))  # a2 had no English before
        self.assertTrue(seen[0]["grayscale"])  # judged from the thumbnail
        self.assertEqual(self.messages(2), ["AI 설명 다시 쓰기: 초안", "대기열: redraft-a2 PC가 맡음"])
        self.assertEqual((self.queue_files("redraft-a2"), list(self.work.iterdir())), ([], []))
    def test_redraft_of_a_photo_taken_down_before(self):
        self.fake.put_file(R, "queue/redraft-zz/item.json", dump_json(queue_items.new_item("redraft-zz", kind="redraft", grayscale=False, now=UPLOADED, file="zz")).encode("utf-8"))
        data = self.fake.read_file(R, "src/photos.json")
        self.assertEqual(self.w.process("redraft-zz"), "published")
        self.assertEqual((self.w.drafter.calls, self.queue_files("redraft-zz")), (0, []))
        self.assertEqual(self.fake.read_file(R, "src/photos.json"), data)
        self.assertEqual(self.messages(1), ["AI 설명 다시 쓰기: zz"])
    def test_redraft_of_a_photo_taken_down_while_drafting(self):
        self.fake.put_file(R, "queue/redraft-n1/item.json", dump_json(queue_items.new_item("redraft-n1", kind="redraft", grayscale=False, now=UPLOADED, file="n1")).encode("utf-8"))
        def taken_down(*a, **kw):
            d = self.photos(); d["rooms"][1]["photos"] = []
            self.fake.put_files(R, {"src/photos.json": photolib.dumps_data(d).encode("utf-8"), "photos/thumb/n1.jpg": None})
            return FakeAI()(*a, **kw)
        self.w.drafter = taken_down
        self.assertEqual(self.w.process("redraft-n1"), "published")
        self.assertEqual(self.queue_files("redraft-n1"), [])
        self.assertEqual(self.photos()["rooms"][1]["photos"], [])


class LostClaimAnswerTests(FakeRepo, unittest.TestCase):
    """A claim whose every try lost its connection (GitHubError, status 0) may still have landed (ruling R12)."""

    def losing_the_claim(self, *, landed):
        """put_json raises a dropped-connection error, after writing if `landed`."""
        real = self.w.gh.put_json
        def put_json(repo, path, data, **kw):
            if landed:
                real(repo, path, data, **kw)
            raise GitHubError("GitHub에 연결하지 못했어요: ConnectionResetError(10054)", 0)
        self.w.gh.put_json = put_json

    def test_claim_that_landed_goes_on(self):
        self.put_item("a"); self.losing_the_claim(landed=True)
        self.assertEqual(self.w.process("a"), "published")
        self.assertEqual(self.queue_files("a"), [])
    def test_claim_that_never_landed_is_skipped(self):
        self.put_item("a"); self.losing_the_claim(landed=False)
        self.assertEqual(self.w.process("a"), "skipped")
        self.assertEqual((self.w.drafter.calls, self.item("a")["status"]), (0, "waiting"))
    def test_claim_error_other_than_a_drop_is_raised(self):
        self.put_item("a")
        def refused(*a, **kw): raise GitHubError("GitHub 403: Resource not accessible", 403)
        self.w.gh.put_json = refused
        with self.assertRaises(GitHubError):
            self.w.process("a")


class FailureTests(FakeRepo, unittest.TestCase):
    """What is recorded as "failed" (a person has to look), what is not (GitHub trouble), and never over another's item."""

    def assert_failed(self, name, error):
        self.assertEqual(self.w.process(name), "failed")
        self.assertEqual((self.item(name)["status"], self.item(name)["error"]), ("failed", error))
        self.assertEqual(self.messages(1), [f"대기열: {name} AI 실패"])

    def test_no_failure_record_brings_back_an_item_published_meanwhile(self):
        self.as_github(); self.put_item("a")
        real, puts = self.w.gh.put_json, []
        def lenient_put_json(repo, path, data, **kw):
            # The fake refuses a contents PUT whose sha is stale (409); real GitHub might create a missing file instead.
            puts.append(path)
            if len(puts) == 1:
                return real(repo, path, data, **kw)  # the claim
            self.fake.put_file(R, path, dump_json(data).encode("utf-8"))
        self.w.gh.put_json = lenient_put_json
        def published_then_failed(*a, **kw):  # another worker took the stale claim over and published the photo
            self.fake.put_files(R, {f"queue/a/{f}": None for f in ("full.jpg", "thumb.jpg", "item.json")})
            return FakeAI(fail=True)(*a, **kw)
        self.w.drafter = published_then_failed
        with self.assertLogs("nocturne.worker", "WARNING") as logs:
            self.assertEqual(self.w.process("a"), "failed")
        self.assertIn("대기열: a ", logs.output[0])
        self.assertEqual((self.queue_files("a"), self.messages(1)), ([], ["fake commit"]))  # nothing after the other's
    def test_no_failure_record_over_a_claim_taken_over(self):
        self.as_github(); self.put_item("a")
        def taken_over_then_failed(*a, **kw):
            later = queue_items.claim(self.item("a"), "github", NOW + timedelta(minutes=11))
            self.fake.put_file(R, "queue/a/item.json", dump_json(later).encode("utf-8"))
            return FakeAI(fail=True)(*a, **kw)
        self.w.drafter = taken_over_then_failed
        with self.assertLogs("nocturne.worker", "WARNING"):
            self.assertEqual(self.w.process("a"), "failed")
        self.assertEqual((self.item("a")["status"], self.item("a")["error"]), ("github", None))
    def test_missing_queue_photo_files(self):
        self.put_item("a"); self.fake.delete_file(R, "queue/a/full.jpg")
        self.assert_failed("a", "대기열 사진 파일이 없어요")
        self.put_item("b"); self.fake.delete_file(R, "queue/b/thumb.jpg")
        self.assert_failed("b", "대기열 사진 파일이 없어요")
        self.assertEqual(self.w.drafter.calls, 0)
    def test_thumbnail_gone_when_fetched(self):
        self.put_item("a")
        real = self.w.gh.get_bytes
        def gone_first(repo, path):
            self.fake.delete_file(R, path)
            return real(repo, path)  # 404
        self.w.gh.get_bytes = gone_first
        self.assert_failed("a", "대기열 사진 파일이 없어요")
    def test_unreadable_picture(self):
        self.fake.put_file(R, "queue/redraft-n1/item.json", dump_json(queue_items.new_item("redraft-n1", kind="redraft", grayscale=False, now=UPLOADED, file="n1")).encode("utf-8"))
        self.fake.put_file(R, "photos/thumb/n1.jpg", b"not a jpeg")
        data = self.fake.read_file(R, "src/photos.json")
        self.assert_failed("redraft-n1", "사진을 읽을 수 없어요")
        self.assertEqual((self.fake.read_file(R, "src/photos.json"), self.w.drafter.calls), (data, 0))
        self.assertEqual(list(self.work.iterdir()), [])
    def test_github_trouble_is_not_recorded(self):
        for name, err in (("a", GitHubError("GitHub 502: bad gateway", 502)), ("b", GitHubError("GitHub에 연결하지 못했어요", 0))):
            with self.subTest(err.status):
                self.put_item(name)
                def failing(repo, path, err=err): raise err
                self.w.gh.get_bytes = failing
                with self.assertRaises(GitHubError):
                    self.w.process(name)
                self.assertEqual((self.item(name)["status"], self.item(name)["error"]), ("pc", None))  # left to the stale rule
    def test_drafted_room_gone(self):
        self.put_item("a"); self.w.drafter = FakeAI(room="nowhere")
        self.assert_failed("a", "없는 방이에요: nowhere")
        self.assertEqual(len(self.queue_files("a")), 3)
    def test_a_crash_after_the_claim_is_recorded_not_left_to_loop(self):
        # e.g. a malformed Ollama reply: left claimed, the item would be claimed again every 10 minutes forever
        def malformed(*a, **kw): raise KeyError("response")
        def no_room(*a, **kw):
            draft = FakeAI()(*a, **kw); del draft["room"]  # the crash comes inside the publish commit's build
            return draft
        for name, drafter in (("a", malformed), ("b", no_room)):
            with self.subTest(name):
                self.put_item(name); self.w.drafter = drafter
                data = self.fake.read_file(R, "src/photos.json")
                with self.assertLogs("nocturne.worker", "ERROR") as logs:
                    self.assert_failed(name, "AI 처리 중 문제가 생겼어요")
                self.assertIsNotNone(logs.records[0].exc_info)  # the traceback is in the log
                self.assertEqual((len(self.queue_files(name)), self.fake.read_file(R, "src/photos.json")), (3, data))
                self.assertEqual(list(self.work.iterdir()), [])
                self.assertEqual(self.w.process(name), "skipped")  # a failed item waits for a person


class ReleaseTests(FakeRepo, unittest.TestCase):
    """When the PC's AI gives up, the item goes back to waiting so that GitHub (e4b) can take over (ruling L)."""

    def test_pc_ai_failure_hands_the_item_back_to_waiting(self):
        self.put_item("a", date="2025.11.30"); self.w.drafter = FakeAI(fail=True)
        before = self.item("a")
        self.assertEqual(self.w.process("a"), "released")
        self.assertEqual(self.item("a"), {**before, "error": "Ollama가 꺼져 있어요. Ollama를 켠 뒤 다시 시도하거나 직접 입력하세요."})
        # the message has "다시 시도" in it, so draft.yml starts on this push
        self.assertEqual(self.messages(2), ["대기열: a 다시 시도 (PC AI 실패)", "대기열: a PC가 맡음"])
        self.assertEqual((self.queue_files("a"), list(self.work.iterdir())), (["queue/a/full.jpg", "queue/a/item.json", "queue/a/thumb.jpg"], []))

    def test_the_pc_leaves_a_released_item_alone_for_thirty_minutes(self):
        clock = [NOW]
        self.w.now_fn = lambda: clock[0]
        self.put_item("a"); self.put_item("b", uploaded_at=queue_items.iso(UPLOADED + timedelta(seconds=1)))
        self.w.drafter = FakeAI(fail=True)
        self.assertEqual(self.w.process("a"), "released")
        self.assertEqual(self.w.takeable(), ["b"])
        clock[0] = NOW + timedelta(minutes=29)
        self.assertEqual(self.w.takeable(), ["b"])
        clock[0] = NOW + timedelta(minutes=31)
        self.assertEqual(self.w.takeable(), ["a", "b"])
        self.assertEqual(self.w.released, {})  # forgotten once the time is up

    def test_github_takes_a_released_item_and_records_its_own_failure(self):
        self.put_item("a"); self.w.drafter = FakeAI(fail=True)
        self.assertEqual(self.w.process("a"), "released")
        github = Worker(GitHub("test-token", api=self.fake.url), by="github", model="gemma4:e4b-it-qat", workdir=self.work,
                        drafter=FakeAI(fail=True), now_fn=lambda: NOW)
        self.assertEqual(github.takeable(), ["a"])
        self.assertEqual(github.process("a"), "failed")
        self.assertEqual((self.item("a")["status"], self.item("a")["by"]), ("failed", "github"))
        self.assertEqual(github.released, {})

    def test_no_release_over_a_claim_taken_over(self):
        self.put_item("a")
        def taken_over_then_failed(*a, **kw):
            later = queue_items.claim(self.item("a"), "github", NOW + timedelta(minutes=11))
            self.fake.put_file(R, "queue/a/item.json", dump_json(later).encode("utf-8"))
            return FakeAI(fail=True)(*a, **kw)
        self.w.drafter = taken_over_then_failed
        with self.assertLogs("nocturne.worker", "WARNING"):
            self.assertEqual(self.w.process("a"), "skipped")
        self.assertEqual((self.item("a")["status"], self.item("a")["by"], self.messages(1)), ("github", "github", ["fake commit"]))

    def test_other_pc_failures_are_still_recorded(self):
        self.put_item("a"); self.fake.delete_file(R, "queue/a/full.jpg")
        self.assertEqual(self.w.process("a"), "failed")
        self.assertEqual(self.item("a")["status"], "failed")
        self.assertEqual(self.w.released, {})


class HandoffTests(FakeRepo, unittest.TestCase):
    """The Claude pass of draft.yml hands an item Claude gave up on back to waiting, for the e4b pass of the same run."""

    def github(self, drafter, ai_failure=None, model="gemma4:e4b-it-qat"):
        more = {} if ai_failure is None else {"ai_failure": ai_failure}
        return Worker(GitHub("test-token", api=self.fake.url), by="github", model=model, workdir=self.work,
                      drafter=drafter, now_fn=lambda: NOW, **more)

    def test_claude_failure_goes_to_the_ollama_pass(self):
        self.put_item("a", date="2025.11.30")
        before = self.item("a")
        claude = self.github(failing("Claude API 권한이나 크레딧을 확인해 주세요"), "handoff", model="claude-opus-5-5")
        self.assertEqual(claude.process("a"), "handed off")
        # waiting again with the reason kept; uploaded_at is unchanged
        self.assertEqual(self.item("a"), {**before, "error": "Claude API 권한이나 크레딧을 확인해 주세요"})
        messages = self.messages(2)
        self.assertEqual(messages, ["대기열: a Claude 실패, Ollama로 넘김", "대기열: a GitHub가 맡음"])
        for word in ("올림", "다시 시도"):  # a guard: pushed with any token but GITHUB_TOKEN, either would start draft.yml
            self.assertNotIn(word, messages[0])
        self.assertEqual((claude.released, self.queue_files("a"), list(self.work.iterdir())),
                         ({}, ["queue/a/full.jpg", "queue/a/item.json", "queue/a/thumb.jpg"], []))
        ollama = self.github(FakeAI(), "fail")
        self.assertEqual(ollama.takeable(), ["a"])
        self.assertEqual(ollama.process("a"), "published")
        _, p = photolib.find_photo(self.photos(), "a")
        self.assertEqual((p["ai"]["model"], p["date"], self.queue_files("a")), ("gemma4:e4b-it-qat", "2025.11.30", []))

    def test_a_redraft_is_handed_off_too(self):
        # requested this moment: GitHub takes it at once
        self.fake.put_file(R, "queue/redraft-n1/item.json", dump_json(queue_items.new_item("redraft-n1", kind="redraft", grayscale=False, now=NOW, file="n1")).encode("utf-8"))
        claude = self.github(failing("Claude API 요청이 너무 많아요"), "handoff", model="claude-opus-5-5")
        self.assertEqual(claude.process("redraft-n1"), "handed off")
        self.assertEqual((self.item("redraft-n1")["status"], self.item("redraft-n1")["error"]), ("waiting", "Claude API 요청이 너무 많아요"))
        self.assertEqual(self.photos(), SITE)

    def test_no_handoff_over_a_claim_taken_over(self):
        self.put_item("a")
        def taken_over_then_failed(*a, **kw):
            later = queue_items.claim(self.item("a"), "pc", NOW + timedelta(minutes=11))
            self.fake.put_file(R, "queue/a/item.json", dump_json(later).encode("utf-8"))
            return failing("Claude API 요청이 너무 많아요")(*a, **kw)
        claude = self.github(taken_over_then_failed, "handoff")
        with self.assertLogs("nocturne.worker", "WARNING"):
            self.assertEqual(claude.process("a"), "skipped")
        self.assertEqual((self.item("a")["status"], self.item("a")["error"], self.messages(1)), ("pc", None, ["fake commit"]))

    @staticmethod
    def sdk_mismatch(*a, **kw):
        raise TypeError("create() got an unexpected keyword argument 'fallbacks'")  # not a CuratorError: a crash

    def test_a_crash_on_the_claude_path_is_handed_off_not_left_failed(self):
        self.put_item("a")
        claude = self.github(self.sdk_mismatch, "handoff", model="claude-opus-5-5")
        with self.assertLogs("nocturne.worker", "ERROR") as logs:
            self.assertEqual(claude.process("a"), "handed off")
        self.assertIsNotNone(logs.records[0].exc_info)  # the traceback is in the log
        self.assertEqual((self.item("a")["status"], self.item("a")["by"], self.item("a")["error"]),
                         ("waiting", None, "AI 처리 중 문제가 생겼어요"))
        message = self.messages(1)[0]
        self.assertEqual(message, "대기열: a Claude 실패, Ollama로 넘김")
        for word in ("올림", "다시 시도"):
            self.assertNotIn(word, message)
        self.assertEqual((claude.handoffs, list(self.work.iterdir())), ({"a": "AI 처리 중 문제가 생겼어요"}, []))
        ollama = self.github(FakeAI(), "fail")
        self.assertEqual(ollama.process("a"), "published")
        self.assertEqual(photolib.find_photo(self.photos(), "a")[1]["ai"]["model"], "gemma4:e4b-it-qat")

    HANDED_OFF = (curator.CLAUDE_NO_KEY, curator.CLAUDE_NO_PACKAGE, curator.CLAUDE_BAD_KEY, curator.CLAUDE_NO_ACCESS,
                  curator.CLAUDE_BUSY, curator.CLAUDE_OFFLINE, curator.CLAUDE_REFUSED, curator.CLAUDE_CUT_OFF,
                  "Claude API 오류 500", "Claude API 오류 529 (overloaded_error, req_011CAbc)",
                  "Claude의 답을 읽을 수 없어요 (모르는 방이에요)", worker.CRASHED)

    def test_the_claude_pass_leaves_what_a_claude_pass_handed_off(self):
        # asking Claude again would most likely fail the same way, and cost again; e4b and the PC take these
        names = [f"h{n:02d}" for n in range(len(self.HANDED_OFF))]
        for n, (name, error) in enumerate(zip(names, self.HANDED_OFF)):
            self.put_item(name, error=error, uploaded_at=queue_items.iso(UPLOADED + timedelta(seconds=n)))
        later = queue_items.iso(UPLOADED + timedelta(seconds=30))
        self.put_item("pc", error=curator.OFF_MESSAGE, uploaded_at=later)  # handed back by the PC: Claude may manage it
        self.put_item("new", uploaded_at=queue_items.iso(UPLOADED + timedelta(seconds=31)))
        claude = self.github(FakeClaude(), "handoff", model="claude-opus-5-5")
        self.assertEqual(claude.takeable(), ["pc", "new"])
        before = self.fake.commits(R)
        for name in names:
            self.assertEqual(claude.process(name), "skipped")
        self.assertEqual((self.fake.commits(R), claude.drafter.asked), (before, []))
        self.assertEqual(self.github(FakeAI(), "fail").takeable(), names + ["pc", "new"])  # the e4b pass
        self.assertEqual(self.w.takeable(), names + ["pc", "new"])  # the PC, five minutes after the upload
        ollama = self.github(FakeAI(), "fail")
        self.assertEqual(ollama.process("h06"), "published")
        self.assertEqual(photolib.find_photo(self.photos(), "h06")[1]["ai"]["model"], "gemma4:e4b-it-qat")

    def test_a_retry_from_the_admin_page_reaches_claude_again(self):
        self.put_item("a")
        claude = self.github(FakeClaude(fail=curator.CLAUDE_REFUSED), "handoff", model="claude-opus-5-5")
        self.assertEqual(claude.process("a"), "handed off")
        self.assertEqual(claude.takeable(), [])
        self.assertEqual(self.github(FakeAI(fail=True), "fail").process("a"), "failed")  # e4b's claim cleared error
        self.assertEqual(self.item("a")["error"], curator.OFF_MESSAGE)
        # 다시 시도 in the admin page writes the item back as admin/lib/queue.js toWaiting does: error cleared
        retried = {**self.item("a"), "status": "waiting", "error": None, "claimed_at": None, "by": None}
        self.fake.put_file(R, "queue/a/item.json", dump_json(retried).encode("utf-8"))
        claude.drafter = FakeClaude()
        self.assertEqual(claude.takeable(), ["a"])
        self.assertEqual(claude.process("a"), "published")
        self.assertEqual(photolib.find_photo(self.photos(), "a")[1]["ai"]["model"], "claude-opus-5-5")

    def test_a_crash_in_fail_mode_is_still_recorded(self):
        self.put_item("a")
        with self.assertLogs("nocturne.worker", "ERROR"):
            self.assertEqual(self.github(self.sdk_mismatch, "fail").process("a"), "failed")
        self.assertEqual((self.item("a")["status"], self.item("a")["error"]), ("failed", "AI 처리 중 문제가 생겼어요"))
        self.assertEqual(self.messages(1), ["대기열: a AI 실패"])

    def test_without_a_mode_the_worker_decides(self):
        self.put_item("a"); self.put_item("b")
        self.assertEqual(self.github(FakeAI(fail=True)).process("a"), "failed")  # GitHub's e4b: a person has to look
        self.w.drafter = FakeAI(fail=True)
        self.assertEqual(self.w.process("b"), "released")  # the PC hands it back, as before
        self.assertEqual(self.messages(1), ["대기열: b 다시 시도 (PC AI 실패)"])
        self.assertEqual((self.item("a")["status"], self.item("b")["status"]), ("failed", "waiting"))
        with self.assertRaises(ValueError):
            self.github(FakeAI(), "later")


class RedraftEditTests(FakeRepo, unittest.TestCase):
    """A redraft replaces only the texts a person has not changed since the request was read (ruling R16)."""

    def redraft(self, file, edit):
        self.fake.put_file(R, f"queue/redraft-{file}/item.json", dump_json(queue_items.new_item(f"redraft-{file}", kind="redraft", grayscale=False, now=UPLOADED, file=file)).encode("utf-8"))
        def edited_meanwhile(*a, **kw):
            d = self.photos(); edit(photolib.find_photo(d, file)[1])
            self.fake.put_file(R, "src/photos.json", photolib.dumps_data(d).encode("utf-8"))
            return FakeAI()(*a, **kw)
        self.w.drafter = edited_meanwhile
        self.assertEqual(self.w.process(f"redraft-{file}"), "published")
        self.assertEqual(self.queue_files(f"redraft-{file}"), [])
        return photolib.find_photo(self.photos(), file)

    def test_a_title_changed_meanwhile_is_kept(self):
        # edited straight in photos.json, so ai.fields still lists the title: it must not stay marked as AI text
        room, p = self.redraft("a2", lambda p: p.update(title="내가 고침"))
        self.assertEqual((room["id"], p["title"], p["alt"], p["ai"]),
                         ("river", "내가 고침", "초안 설명",
                          {"model": "gemma4:12b-it-qat", "fields": ["alt", "title_en", "alt_en"], "confidence": 0.61}))
    def test_a_photo_without_ai_record(self):
        _, p = self.redraft("n1", lambda p: p.update(alt="내 설명"))
        self.assertEqual(p, {"file": "n1", "title": "초안", "alt": "내 설명", "date": "2025.11.30",
                             "title_en": "Draft", "alt_en": "A draft description",
                             "ai": {"model": "gemma4:12b-it-qat", "fields": ["title", "title_en", "alt_en"]}})
    def test_a_photo_without_english_gets_it(self):
        # nothing changed since the request, and a field that is missing both times is the same, so English is written
        _, p = self.redraft("a2", lambda p: None)
        self.assertEqual((p["title"], p["alt"], p["title_en"], p["alt_en"]), ("초안", "초안 설명", "Draft", "A draft description"))
        self.assertEqual(p["ai"], {"model": "gemma4:12b-it-qat", "fields": ["title", "alt", "title_en", "alt_en"], "confidence": 0.61})
    def test_an_english_title_changed_meanwhile_is_kept(self):
        _, p = self.redraft("n1", lambda p: p.update(title_en="My title"))
        self.assertEqual(p, {"file": "n1", "title": "초안", "alt": "초안 설명", "date": "2025.11.30",
                             "title_en": "My title", "alt_en": "A draft description",
                             "ai": {"model": "gemma4:12b-it-qat", "fields": ["title", "alt", "alt_en"]}})
    def test_english_added_by_a_person_meanwhile_is_kept(self):
        # a2 had no English when the request was read; a person gave it a title meanwhile
        _, p = self.redraft("a2", lambda p: p.update(title_en="Under the bridge"))
        self.assertEqual((p["title"], p["title_en"], p["alt_en"]), ("초안", "Under the bridge", "A draft description"))
        self.assertEqual(p["ai"], {"model": "gemma4:12b-it-qat", "fields": ["title", "alt", "alt_en"], "confidence": 0.61})
    def test_the_texts_changed_meanwhile_are_all_kept(self):
        mine = {"title": "내 제목", "alt": "내 설명", "title_en": "My title", "alt_en": "My description"}
        _, p = self.redraft("n1", lambda p: p.update(mine))
        self.assertEqual(p, {"file": "n1", "date": "2025.11.30", **mine})  # only the request is removed
    def test_korean_changed_meanwhile_still_rewrites_the_english(self):
        _, p = self.redraft("n1", lambda p: p.update(title="내 제목", alt="내 설명"))
        self.assertEqual(p, {"file": "n1", "title": "내 제목", "alt": "내 설명", "date": "2025.11.30",
                             "title_en": "Draft", "alt_en": "A draft description",
                             "ai": {"model": "gemma4:12b-it-qat", "fields": ["title_en", "alt_en"]}})


class TakeableTests(FakeRepo, unittest.TestCase):
    def paths(self):
        return {path.removeprefix(f"/repos/{R}/contents/") for _, path in self.fake.requests}

    def test_reads_item_json_only_when_its_folder_changed(self):
        clock = [NOW]
        self.w.now_fn = lambda: clock[0]
        self.put_item("a", uploaded_at=queue_items.iso(NOW - timedelta(seconds=290)))  # too new for the PC, for now
        self.put_item("b", uploaded_at=queue_items.iso(NOW - timedelta(seconds=310)))
        self.put_item("c", uploaded_at=queue_items.iso(NOW - timedelta(seconds=330)), status="failed")
        self.assertEqual(self.w.takeable(), ["b"])
        self.fake.requests.clear()
        clock[0] = NOW + timedelta(seconds=15)  # the time is judged again on every call
        self.assertEqual(self.w.takeable(), ["b", "a"])  # oldest upload first
        self.assertEqual(self.paths(), {"queue"})
        self.fake.put_file(R, "queue/c/item.json", dump_json({**self.item("c"), "status": "waiting"}).encode("utf-8"))  # 다시 시도
        self.fake.requests.clear()
        self.assertEqual(self.w.takeable(), ["c", "b", "a"])
        self.assertEqual(self.paths(), {"queue", "queue/c/item.json"})
        self.fake.put_files(R, {f"queue/b/{f}": None for f in ("full.jpg", "thumb.jpg", "item.json")})
        self.assertEqual(self.w.takeable(), ["c", "a"])
        self.assertEqual(set(self.w._items), {"a", "c"})  # a folder that went away is forgotten
    def test_empty_queue_and_stray_entries(self):
        self.assertEqual(self.w.takeable(), [])
        self.fake.put_files(R, {"queue/README.txt": b"x", "queue/odd/full.jpg": b"x"})  # a file, and a folder without item.json
        self.put_item("a")
        self.assertEqual(self.w.takeable(), ["a"])
    def test_stale_claims_are_taken(self):
        self.put_item("a", status="github", by="github", claimed_at=queue_items.iso(NOW - timedelta(minutes=11)))
        self.put_item("b", status="github", by="github", claimed_at=queue_items.iso(NOW - timedelta(minutes=5)))
        self.assertEqual(self.w.takeable(), ["a"])

    BROKEN = {"notjson": b"{ not json", "list": b"[1, 2]", "text": b'"waiting"', "binary": b"\xff\xfe\x00",
              "nofields": b'{"status": "waiting"}', "badtime": b'{"status": "pc", "claimed_at": "yesterday", "uploaded_at": "x"}'}

    def put_broken(self):
        self.fake.put_files(R, {f"queue/{name}/item.json": raw for name, raw in self.BROKEN.items()})

    def test_unreadable_items_are_skipped_and_logged_once(self):
        # shown in the admin page as "확인할 수 없는 항목"; one of them must not stop the others from being taken
        self.put_item("a"); self.put_broken()
        with self.assertLogs("nocturne.worker", "WARNING") as logs:
            self.assertEqual(self.w.takeable(), ["a"])
        self.assertEqual(sorted(name for name in self.BROKEN if any(f"queue/{name}/" in line for line in logs.output)), sorted(self.BROKEN))
        with self.assertNoLogs("nocturne.worker", "WARNING"):  # unchanged folders are neither read nor logged again
            self.assertEqual(self.w.takeable(), ["a"])
        self.w.by, self.w.now_fn = "github", lambda: NOW + timedelta(seconds=120)
        self.w._items.clear()
        with self.assertLogs("nocturne.worker", "WARNING"):
            self.assertEqual(self.w.takeable(), ["a"])

    def test_process_skips_an_unreadable_item(self):
        self.put_broken()
        before = self.fake.commits(R)
        for name in self.BROKEN:
            with self.subTest(name):
                self.assertEqual(self.w.process(name), "skipped")
        self.assertEqual((self.fake.commits(R), self.w.drafter.calls), (before, 0))


class UpgradeTests(FakeRepo, unittest.TestCase):
    def edit(self, change):
        d = self.photos(); change(d)
        self.fake.put_file(R, "src/photos.json", photolib.dumps_data(d).encode("utf-8"))

    def test_upgrade_uses_the_pc_model_and_the_thumbnail(self):
        self.fake.put_file(R, "photos/thumb/a2.jpg", self.jpeg((300, 200), (90, 90, 90)))
        self.w.model = "something-else"  # the model this worker publishes with; upgrades are always by pc_model
        seen = []
        self.w.drafter = recording(seen)
        self.assertEqual(self.w.upgrade_one(), ("upgraded", "a2"))
        self.assertEqual((seen[0]["model"], seen[0]["grayscale"], seen[0]["image"]), ("gemma4:12b-it-qat", True, self.fake.read_file(R, "photos/thumb/a2.jpg")))
        self.assertEqual(self.messages(1), ["AI 설명 개선: 초안"])
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertIsNone(self.w.upgrade_one())
    def test_only_the_untouched_fields_and_never_the_room(self):
        self.edit(lambda d: d["rooms"][0]["photos"][1].update(title="사람 제목", ai={"model": "gemma4:e4b-it-qat", "fields": ["alt"], "confidence": 0.5}))
        self.w.drafter = FakeAI(room="night")
        self.assertEqual(self.w.upgrade_one(), ("upgraded", "a2"))
        room, p = photolib.find_photo(self.photos(), "a2")
        self.assertEqual((room["id"], p["title"], p["alt"], p["ai"]),
                         ("river", "사람 제목", "초안 설명", {"model": "gemma4:12b-it-qat", "fields": ["alt"], "confidence": 0.5}))
        self.assertEqual(self.messages(1), ["AI 설명 개선: 사람 제목"])
    def test_english_fields_are_upgraded_when_they_are_still_the_models(self):
        self.edit(lambda d: d["rooms"][0]["photos"][1].update(
            title_en="E4B title", alt_en="E4B description", ai={"model": "gemma4:e4b-it-qat", "fields": ["title", "alt", "title_en", "alt_en"], "confidence": 0.5}))
        self.assertEqual(self.w.upgrade_one(), ("upgraded", "a2"))
        room, p = photolib.find_photo(self.photos(), "a2")
        self.assertEqual((room["id"], p["title"], p["alt"], p["title_en"], p["alt_en"]),
                         ("river", "초안", "초안 설명", "Draft", "A draft description"))
        self.assertEqual(p["ai"], {"model": "gemma4:12b-it-qat", "fields": ["title", "alt", "title_en", "alt_en"], "confidence": 0.5})
        self.assertEqual(self.messages(1), ["AI 설명 개선: 초안"])
    def test_only_the_english_fields_a_person_left_are_upgraded(self):
        # a person wrote the Korean texts and the English title; only the English description is still the model's
        self.edit(lambda d: d["rooms"][0]["photos"][1].update(
            title="사람 제목", alt="사람 설명", title_en="My title", alt_en="E4B description",
            ai={"model": "gemma4:e4b-it-qat", "fields": ["alt_en"], "confidence": 0.5}))
        self.assertEqual(self.w.upgrade_one(), ("upgraded", "a2"))
        _, p = photolib.find_photo(self.photos(), "a2")
        self.assertEqual(p, {"file": "a2", "title": "사람 제목", "alt": "사람 설명", "title_en": "My title", "alt_en": "A draft description",
                             "ai": {"model": "gemma4:12b-it-qat", "fields": ["alt_en"], "confidence": 0.5}})
        self.assertEqual(self.messages(1), ["AI 설명 개선: 사람 제목"])
    def test_an_english_field_edited_meanwhile_is_not_upgraded(self):
        def by_a_person(d):
            photolib.find_photo(d, "a2")[1]["ai"]["fields"] = ["title", "alt"]  # what the admin page's save leaves
        self.edit(lambda d: d["rooms"][0]["photos"][1].update(
            title_en="E4B title", alt_en="E4B description", ai={"model": "gemma4:e4b-it-qat", "fields": ["title", "alt", "title_en", "alt_en"], "confidence": 0.5}))
        real = self.w.drafter
        def edited(*a, **kw):
            self.edit(by_a_person)
            return real(*a, **kw)
        self.w.drafter = edited
        self.assertEqual(self.w.upgrade_one(), ("upgraded", "a2"))
        _, p = photolib.find_photo(self.photos(), "a2")
        self.assertEqual((p["title"], p["title_en"], p["alt_en"]), ("초안", "E4B title", "E4B description"))
        self.assertEqual(p["ai"]["fields"], ["title", "alt"])
    def test_person_edited_everything_meanwhile(self):
        def by_a_person(d):
            p = d["rooms"][0]["photos"][1]
            p.update(title="사람 제목", alt="사람 설명"); del p["ai"]
        def edited(*a, **kw):
            self.edit(by_a_person)
            return FakeAI()(*a, **kw)
        self.w.drafter = edited
        before = self.fake.commits(R)
        self.assertEqual(self.w.upgrade_one(), ("changed", "a2"))
        self.assertEqual(self.fake.commits(R), before + 1)  # the person's edit, and nothing from the worker
        self.assertEqual(photolib.find_photo(self.photos(), "a2")[1], {"file": "a2", "title": "사람 제목", "alt": "사람 설명"})
    def test_taken_down_meanwhile(self):
        def taken_down(*a, **kw):
            self.edit(lambda d: d["rooms"][0]["photos"].pop())
            return FakeAI()(*a, **kw)
        self.w.drafter = taken_down
        self.assertEqual(self.w.upgrade_one(), ("changed", "a2"))
        self.assertEqual(self.photos()["rooms"][0]["photos"], [SITE["rooms"][0]["photos"][0]])
    def test_missing_or_unreadable_thumbnail_counts_as_failed(self):
        self.edit(lambda d: d["rooms"][1]["photos"][0].update(ai={"model": "gemma4:e4b-it-qat", "fields": ["title", "alt"]}))
        self.fake.delete_file(R, "photos/thumb/a2.jpg")
        self.fake.put_file(R, "photos/thumb/n1.jpg", b"not a jpeg")
        self.assertEqual(self.w.upgrade_one(), ("failed", "a2"))
        self.assertEqual(self.w.upgrade_one(), ("failed", "n1"))
        self.assertEqual((self.w.skip, self.w.drafter.calls), ({"a2", "n1"}, 0))
        self.assertIsNone(self.w.upgrade_one())
        self.assertEqual(list(self.work.iterdir()), [])
    def test_trouble_with_github_is_raised_not_skipped(self):
        self.fake.fail_next("GET", f"/repos/{R}/contents/photos/thumb/a2.jpg", 502, times=5)  # every try, drops included
        with self.assertRaises(GitHubError):
            self.w.upgrade_one()
        self.assertEqual(self.w.skip, set())
    def test_only_text_by_a_model_to_upgrade_from(self):
        # a1 written by Claude and n1 by the PC's 12B are left alone; only a2, by e4b, is rewritten
        def written(d):
            d["rooms"][0]["photos"][0]["ai"] = {"model": "claude-opus-5-5", "fields": ["title", "alt"], "confidence": 0.9}
            d["rooms"][1]["photos"][0]["ai"] = {"model": "gemma4:12b-it-qat", "fields": ["title", "alt"]}
        self.edit(written)
        before = self.photos()
        self.assertEqual(self.w.upgrade_one(), ("upgraded", "a2"))
        self.assertIsNone(self.w.upgrade_one())
        self.assertEqual(self.w.drafter.calls, 1)
        for file in ("a1", "n1"):
            self.assertEqual(photolib.find_photo(self.photos(), file)[1], photolib.find_photo(before, file)[1])
    def test_skip_is_per_photo(self):
        self.edit(lambda d: d["rooms"][1]["photos"][0].update(ai={"model": "gemma4:e4b-it-qat", "fields": ["title", "alt"]}))
        self.w.drafter = FakeAI(fail=True)
        self.assertEqual(self.w.upgrade_one(), ("failed", "a2"))
        self.w.drafter = FakeAI()
        self.assertEqual(self.w.upgrade_one(), ("upgraded", "n1"))
        self.w.skip.clear()
        self.assertEqual(self.w.upgrade_one(), ("upgraded", "a2"))


class MainTests(FakeRepo, unittest.TestCase):
    """worker.py --by github --check / --run as the draft workflow runs it."""

    def setUp(self):
        super().setUp()
        self.output = self.tmp / "github_output"
        self.output.write_text("earlier=1\n", encoding="utf-8")

    def run_main(self, *argv, drafter=None, claude=None, key="sk-ant-test"):
        """main(argv) at NOW + 120 s: (exit code, stdout, GITHUB_OUTPUT). `drafter` stands in for the Ollama drafter,
        `claude` for curator.claude_draft (by default a FakeClaude that fails, so an unasked call shows);
        `key` is ANTHROPIC_API_KEY (None: not set)."""
        env = {"GITHUB_TOKEN": "test-token", "GITHUB_OUTPUT": str(self.output), "NOCTURNE_MODEL": "gemma4:e4b-it-qat",
               "NOCTURNE_CLAUDE_MODEL": ""}
        connect = lambda token: GitHub(token, api=self.fake.url)
        make = functools.partial(Worker, drafter=drafter or FakeAI(), now_fn=lambda: NOW + timedelta(seconds=120))
        claude = claude or FakeClaude(fail="Claude는 --ai claude에서만 불러요")
        with mock.patch.dict(os.environ, env), mock.patch.object(worker, "GitHub", connect), mock.patch.object(worker, "Worker", make), \
                mock.patch.object(worker.curator, "claude_draft", claude), contextlib.redirect_stdout(io.StringIO()) as printed:
            os.environ.pop("ANTHROPIC_API_KEY", None)
            if key is not None:
                os.environ["ANTHROPIC_API_KEY"] = key
            code = worker.main(list(argv))
        return code, printed.getvalue(), self.output.read_text(encoding="utf-8")

    def test_check_lists_the_names_and_changes_nothing(self):
        self.put_item("a", uploaded_at=queue_items.iso(NOW + timedelta(seconds=120)))  # uploaded this moment: GitHub takes it at once
        self.put_item("b"); self.put_item("c", status="failed")
        before = self.fake.commits(R)
        self.assertEqual(self.run_main("--by", "github", "--check"), (0, "b,a\n", "earlier=1\nnames=b,a\n"))
        self.assertEqual(self.fake.commits(R), before)
    def test_check_with_nothing_to_do(self):
        self.assertEqual(self.run_main("--by", "github", "--check"), (0, "\n", "earlier=1\nnames=\n"))
    def test_check_lists_the_others_when_an_item_json_is_unreadable(self):
        self.put_item("a"); self.fake.put_file(R, "queue/bad/item.json", b"{ not json")
        with self.assertLogs("nocturne.worker", "WARNING"):
            self.assertEqual(self.run_main("--by", "github", "--check"), (0, "a\n", "earlier=1\nnames=a\n"))
    def test_run_publishes_with_the_model_named_in_the_environment(self):
        self.put_item("a")
        code, printed, output = self.run_main("--by", "github", "--run")
        self.assertEqual((code, output), (0, "earlier=1\npublished=1\n"))
        self.assertIn("published: a", printed)
        self.assertEqual(photolib.find_photo(self.photos(), "a")[1]["ai"]["model"], "gemma4:e4b-it-qat")
        self.assertEqual(self.messages(2), ["사진 게시: 초안", "대기열: a GitHub가 맡음"])
    def test_run_goes_on_after_an_item_fails_on_github(self):
        self.put_item("a"); self.put_item("b", uploaded_at=queue_items.iso(UPLOADED - timedelta(seconds=10)))  # b goes first
        # every try fails, so a dropped error response cannot let b through on a repeat
        self.fake.fail_next("GET", f"/repos/{R}/contents/queue/b/thumb.jpg", 500, times=5)
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            code, printed, output = self.run_main("--by", "github", "--run")
        self.assertEqual((code, output), (1, "earlier=1\npublished=1\n"))
        self.assertTrue(errors.getvalue().startswith("error: b: GitHub 500"), errors.getvalue())
        self.assertEqual(self.queue_files("a"), [])
    def test_run_goes_on_after_a_crash_and_writes_the_count(self):
        self.put_item("a", uploaded_at=queue_items.iso(UPLOADED - timedelta(seconds=10))); self.put_item("b")  # a goes first
        real = Worker.process
        def crashing(worker_self, name):
            if name == "a":  # a crash that escapes process (before any claim)
                raise RuntimeError("boom")
            return real(worker_self, name)
        with mock.patch.object(Worker, "process", crashing), contextlib.redirect_stderr(io.StringIO()) as errors:
            code, printed, output = self.run_main("--by", "github", "--run")
        self.assertEqual((code, output), (1, "earlier=1\npublished=1\n"))
        self.assertIn("error: a: RuntimeError: boom", errors.getvalue())
        self.assertIn("Traceback", errors.getvalue())
        self.assertIn("published: b", printed)
        self.assertEqual((self.queue_files("b"), self.item("a")["status"]), ([], "waiting"))
    def test_run_records_a_crash_after_the_claim_and_goes_on(self):
        self.put_item("a", uploaded_at=queue_items.iso(UPLOADED - timedelta(seconds=10))); self.put_item("b")  # a goes first
        answers = [RuntimeError("boom"), FakeAI()]
        def drafter(*a, **kw):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer(*a, **kw)
        with self.assertLogs("nocturne.worker", "ERROR"):
            code, printed, output = self.run_main("--by", "github", "--run", drafter=drafter)
        self.assertEqual((code, output), (0, "earlier=1\npublished=1\n"))
        self.assertEqual((self.item("a")["status"], self.item("a")["error"]), ("failed", "AI 처리 중 문제가 생겼어요"))
        self.assertEqual(printed.splitlines(), ["failed: a", "published: b"])

    # --- --ai claude: the first pass of draft.yml ---

    def test_claude_pass_publishes_what_claude_wrote(self):
        self.put_item("a", uploaded_at=queue_items.iso(NOW + timedelta(seconds=120)))  # uploaded this moment
        claude = FakeClaude(answered_by="claude-opus-4-8")  # a fallback model answered
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=claude)
        self.assertEqual((code, printed, output), (0, "published: a\n", "earlier=1\npublished=1\ndone=1\nseen=a\n"))
        self.assertEqual(claude.asked, ["claude-opus-5-5"])
        _, p = photolib.find_photo(self.photos(), "a")
        self.assertEqual((p["title"], p["alt"], p["ai"]),
                         ("클로드 초안", "클로드 설명", {"model": "claude-opus-4-8", "fields": ["title", "alt", "title_en", "alt_en"], "confidence": 0.9}))
        self.assertEqual((p["title_en"], p["alt_en"]), ("Claude draft", "A description by Claude"))
        self.assertEqual(self.messages(2), ["사진 게시: 클로드 초안", "대기열: a GitHub가 맡음"])
    def test_claude_failure_hands_off_with_a_warning_and_the_ollama_pass_takes_it(self):
        self.put_item("a")
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude",
                                              claude=FakeClaude(fail="Claude API 권한이나 크레딧을 확인해 주세요"))
        # Claude only handed off (no done=1): it looks broken, so the e4b pass takes every waiting photo
        self.assertEqual((code, output), (0, "earlier=1\npublished=0\n"))
        # the warning shows on the run's summary page, so a broken key or used-up credit is seen while e4b carries on
        self.assertEqual(printed.splitlines(), ["handed off: a", "::warning title=Claude::a: Claude API 권한이나 크레딧을 확인해 주세요"])
        self.assertEqual((self.item("a")["status"], self.item("a")["error"]), ("waiting", "Claude API 권한이나 크레딧을 확인해 주세요"))
        self.assertEqual(self.messages(1), ["대기열: a Claude 실패, Ollama로 넘김"])
        # the later steps of the same run: what is left is found and drafted by e4b
        self.assertEqual(self.run_main("--by", "github", "--check")[1], "a\n")
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "ollama")
        self.assertEqual((code, printed, output), (0, "published: a\n", "earlier=1\npublished=0\nnames=a\npublished=1\n"))
        self.assertEqual(photolib.find_photo(self.photos(), "a")[1]["ai"]["model"], "gemma4:e4b-it-qat")
    def test_the_warning_is_one_escaped_workflow_command(self):
        self.put_item("a")
        reason = "100% 실패\r\n둘째 줄"  # unescaped, % starts an escape and a line break ends the command
        code, printed, _ = self.run_main("--by", "github", "--run", "--ai", "claude", claude=FakeClaude(fail=reason))
        self.assertEqual((code, printed.splitlines()),
                         (0, ["handed off: a", "::warning title=Claude::a: 100%25 실패%0D%0A둘째 줄"]))
        self.assertEqual(self.item("a")["error"], reason)  # item.json keeps the reason as it was
    def test_claude_pass_without_a_key_takes_nothing(self):
        self.put_item("a")
        before = self.fake.commits(R)
        for key in (None, ""):  # a secret that is not set reaches the step as an empty value
            for action, written in (("--run", "published=0"), ("--check", "names=")):
                with self.subTest(key=key, action=action):
                    code, printed, output = self.run_main("--by", "github", action, "--ai", "claude", key=key)
                    self.assertEqual((code, printed), (0, "Claude API 키가 없어서 Claude 단계를 건너뛰어요\n"))
                    self.assertEqual(output.splitlines()[-1], written)
        self.assertEqual((self.fake.commits(R), self.item("a")["status"]), (before, "waiting"))
    def test_ollama_is_the_default_and_never_asks_claude(self):
        for argv in ((), ("--ai", "ollama")):
            with self.subTest(argv):
                name = f"o{len(argv)}"
                self.put_item(name)
                claude = FakeClaude()
                code, printed, _ = self.run_main("--by", "github", "--run", *argv, claude=claude)
                self.assertEqual((code, printed, claude.asked), (0, f"published: {name}\n", []))
                self.assertEqual(photolib.find_photo(self.photos(), name)[1]["ai"]["model"], "gemma4:e4b-it-qat")
        self.put_item("f")  # the e4b pass records its AI failure for a person, as before
        code, printed, _ = self.run_main("--by", "github", "--run", "--ai", "ollama", drafter=FakeAI(fail=True))
        self.assertEqual((code, printed, self.item("f")["status"]), (0, "failed: f\n", "failed"))

    # --- uploads that land while a pass runs ---

    def late(self, n):
        """A photo uploaded while the pass runs (the admin page commits a batch one photo at a time)."""
        self.put_item(f"late{n}", uploaded_at=queue_items.iso(NOW + timedelta(seconds=120)))

    def test_the_claude_pass_drafts_an_upload_that_lands_while_it_runs(self):
        self.put_item("a")
        claude = UploadingClaude(self.late, 1)
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=claude)
        self.assertEqual((code, output), (0, "earlier=1\npublished=2\ndone=1\nseen=a,late0\n"))
        self.assertEqual(printed.splitlines(), ["published: a", "published: late0"])
        self.assertEqual(claude.asked, ["claude-opus-5-5", "claude-opus-5-5"])
        for name in ("a", "late0"):
            self.assertEqual(photolib.find_photo(self.photos(), name)[1]["ai"]["model"], "claude-opus-5-5")
            self.assertEqual(self.queue_files(name), [])
    def test_the_claude_pass_ends_once_nothing_new_lands(self):
        self.put_item("a")
        claude = UploadingClaude(self.late, 2)  # a brings late0, late0 brings late1, late1 brings nothing
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=claude)
        self.assertEqual((code, output), (0, "earlier=1\npublished=3\ndone=1\nseen=a,late0,late1\n"))
        self.assertEqual(printed.splitlines(), ["published: a", "published: late0", "published: late1"])
        self.assertEqual(len(claude.asked), 3)
    def test_the_claude_pass_takes_each_item_at_most_once(self):
        # handed off, the item is waiting again; the pass must not take it a second time (nor loop on it forever)
        self.put_item("a")
        claude = FakeClaude(fail="알 수 없는 실패")
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=claude)
        self.assertEqual((code, output, claude.asked), (0, "earlier=1\npublished=0\n", ["claude-opus-5-5"]))
        self.assertEqual(printed.splitlines()[0], "handed off: a")
        self.assertEqual(self.item("a")["status"], "waiting")
    def test_the_ollama_pass_takes_only_what_it_was_given(self):
        self.put_item("a"); self.put_item("b")
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "ollama", "--only", "a,zz")
        self.assertEqual((code, printed, output), (0, "published: a\n", "earlier=1\npublished=1\n"))
        self.assertEqual((self.queue_files("a"), self.item("b")["status"]), ([], "waiting"))
    def test_only_nothing_takes_nothing(self):
        self.put_item("a")
        before = self.fake.commits(R)
        for ai in ("ollama", "claude"):
            with self.subTest(ai):
                code, printed, output = self.run_main("--by", "github", "--run", "--ai", ai, "--only", "", claude=FakeClaude())
                self.assertEqual((code, printed), (0, ""))
                self.assertIn("published=0", output.splitlines()[-3:])  # the Claude pass adds done=1, seen=
        self.assertEqual((self.fake.commits(R), self.item("a")["status"]), (before, "waiting"))
    def test_only_bounds_the_claude_pass_too(self):
        self.put_item("a"); self.put_item("b")
        claude = UploadingClaude(self.late, 1)
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", "--only", "b", claude=claude)
        self.assertEqual((code, printed, output), (0, "published: b\n", "earlier=1\npublished=1\ndone=1\nseen=b\n"))
        self.assertEqual((self.item("a")["status"], self.item("late0")["status"]), ("waiting", "waiting"))
    def test_a_later_claude_pass_leaves_a_handed_off_photo_to_e4b(self):
        # e.g. the run's Ollama steps broke: the next run's Claude pass must not ask Claude (and pay) for it again
        self.put_item("a")
        self.run_main("--by", "github", "--run", "--ai", "claude", claude=FakeClaude(fail=curator.CLAUDE_REFUSED))
        claude = FakeClaude()
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=claude)
        self.assertEqual((code, printed, output.splitlines()[-3:], claude.asked), (0, "", ["published=0", "done=1", "seen="], []))
        self.assertEqual(self.run_main("--by", "github", "--check", "--after-claude=")[1], "a\n")
        code, printed, _ = self.run_main("--by", "github", "--run", "--ai", "ollama", "--only", "a")
        self.assertEqual((code, printed, self.queue_files("a")), (0, "published: a\n", []))
    def test_only_is_for_run(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_main("--by", "github", "--check", "--only", "a")

    # --- the Claude pass drafts several photos at once; GitHub writes stay one at a time ---

    def test_the_claude_pass_drafts_several_photos_at_once(self):
        names = ["p0", "p1", "p2"]
        for n, name in enumerate(names):
            self.put_item(name, uploaded_at=queue_items.iso(UPLOADED + timedelta(seconds=n)))
        together = threading.Barrier(worker.CLAUDE_AT_ONCE, timeout=5)  # one at a time, the first call would wait in vain
        class Together(FakeClaude):
            def __call__(self, *a, **kw):
                together.wait()
                return super().__call__(*a, **kw)
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=Together())
        self.assertEqual((code, output), (0, "earlier=1\npublished=3\ndone=1\nseen=p0,p1,p2\n"))
        self.assertEqual(printed.splitlines(), [f"published: {name}" for name in names])  # in upload order
        for name in names:
            self.assertEqual((photolib.find_photo(self.photos(), name)[1]["title"], self.queue_files(name)), ("클로드 초안", []))
        self.assertEqual(self.messages(6).count("사진 게시: 클로드 초안"), 3)

    def test_github_writes_stay_one_at_a_time(self):
        for n in range(4):
            self.put_item(f"p{n}", uploaded_at=queue_items.iso(UPLOADED + timedelta(seconds=n)))
        busy, most, lock = [0], [0], threading.Lock()
        def one_at_a_time(write):
            def counted(self_, *a, **kw):
                with lock:
                    busy[0] += 1
                    most[0] = max(most[0], busy[0])
                try:
                    time.sleep(0.02)  # room for another write to slip in
                    return write(self_, *a, **kw)
                finally:
                    with lock:
                        busy[0] -= 1
            return counted
        with mock.patch.object(GitHub, "put_json", one_at_a_time(GitHub.put_json)), \
                mock.patch.object(GitHub, "commit_files", one_at_a_time(GitHub.commit_files)):
            code, _, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=FakeClaude())
        self.assertEqual((code, output.splitlines()[-3:], most[0]), (0, ["published=4", "done=1", "seen=p0,p1,p2,p3"], 1))

    def test_the_ollama_pass_drafts_one_photo_at_a_time(self):
        # one model on one runner: asking it for several at once only makes each slower
        for n in range(3):
            self.put_item(f"p{n}", uploaded_at=queue_items.iso(UPLOADED + timedelta(seconds=n)))
        busy, most, lock = [0], [0], threading.Lock()
        def drafter(*a, **kw):
            with lock:
                busy[0] += 1
                most[0] = max(most[0], busy[0])
            time.sleep(0.05)
            with lock:
                busy[0] -= 1
            return FakeAI()(*a, **kw)
        code, printed, _ = self.run_main("--by", "github", "--run", "--ai", "ollama", drafter=drafter)
        self.assertEqual((code, printed.splitlines(), most[0]), (0, ["published: p0", "published: p1", "published: p2"], 1))

    def test_one_photo_failing_on_github_leaves_the_others_drafted_at_the_same_time(self):
        self.put_item("a"); self.put_item("b", uploaded_at=queue_items.iso(UPLOADED - timedelta(seconds=10)))  # b goes first
        self.fake.fail_next("GET", f"/repos/{R}/contents/queue/b/thumb.jpg", 500, times=5)
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=FakeClaude())
        self.assertEqual((code, output), (1, "earlier=1\npublished=1\n"))
        self.assertTrue(errors.getvalue().startswith("error: b: GitHub 500"), errors.getvalue())
        self.assertEqual((printed, self.queue_files("a")), ("published: a\n", []))

    # --- after a Claude pass that finished: e4b gets only what Claude handed off ---

    def test_a_claude_pass_that_finishes_says_so(self):
        self.put_item("a")
        code, _, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=FakeClaude())
        self.assertEqual((code, output), (0, "earlier=1\npublished=1\ndone=1\nseen=a\n"))
    def test_a_claude_pass_with_nothing_to_do_finishes_too(self):
        self.assertEqual(self.run_main("--by", "github", "--run", "--ai", "claude", claude=FakeClaude())[2],
                         "earlier=1\npublished=0\ndone=1\nseen=\n")
    def test_no_done_without_a_key_or_after_an_error(self):
        self.put_item("a")
        self.assertNotIn("done=", self.run_main("--by", "github", "--run", "--ai", "claude", key=None)[2])
        self.fake.fail_next("GET", f"/repos/{R}/contents/queue/a/thumb.jpg", 500, times=5)
        with contextlib.redirect_stderr(io.StringIO()):
            code, _, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=FakeClaude())
        self.assertEqual(code, 1)
        self.assertNotIn("done=", output)  # the e4b pass then takes whatever is waiting, as before
    def test_no_done_from_the_ollama_pass(self):
        self.put_item("a")
        self.assertEqual(self.run_main("--by", "github", "--run")[2], "earlier=1\npublished=1\n")

    def test_no_done_when_claude_only_handed_off(self):
        # no credit, a broken key, no SDK: Claude published nothing. This run gets Ollama ready anyway, so its e4b pass
        # takes an upload that landed meanwhile too; the next run's Claude pass would only fail on it and ready Ollama again
        self.put_item("a")
        code, _, output = self.run_main("--by", "github", "--run", "--ai", "claude",
                                        claude=FakeClaude(fail=curator.CLAUDE_NO_ACCESS))
        self.assertEqual((code, output), (0, "earlier=1\npublished=0\n"))
    def test_done_when_claude_published_one_and_handed_off_another(self):
        self.put_item("a"); self.put_item("b", uploaded_at=queue_items.iso(UPLOADED + timedelta(seconds=1)))
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=Picky({"b": curator.CLAUDE_REFUSED}))
        self.assertEqual((code, output), (0, "earlier=1\npublished=1\ndone=1\nseen=a,b\n"))
        self.assertEqual(printed.splitlines()[:2], ["published: a", "handed off: b"])

    def test_after_claude_the_check_leaves_out_only_fresh_uploads_the_claude_pass_never_saw(self):
        # an upload (or a person's 다시 시도) that landed after the Claude pass looked for the last time is Claude's too:
        # the run its push queued drafts it in a moment, where e4b would take it now only after minutes of getting
        # Ollama ready. Everything else that is waiting is e4b's.
        at = lambda n: queue_items.iso(UPLOADED + timedelta(seconds=n))
        self.put_item("refused", error=curator.CLAUDE_REFUSED, uploaded_at=at(1))  # handed off by an earlier Claude pass
        self.put_item("crashed", error=worker.CRASHED, uploaded_at=at(2))
        self.put_item("odd", error="알 수 없는 실패", uploaded_at=at(3))  # handed off by this pass, a note not known as Claude's
        self.put_item("lost", uploaded_at=at(4))  # this pass lost its claim to another write: still waiting, no run queued
        died = queue_items.iso(NOW - timedelta(seconds=queue_items.STALE_SECONDS))
        self.put_item("stale", status="pc", by="pc", claimed_at=died, uploaded_at=at(5))  # a claim that died meanwhile
        self.put_item("pc", error=curator.OFF_MESSAGE, uploaded_at=at(6))  # handed back by the PC: its 다시 시도 queued a run
        self.put_item("late", uploaded_at=queue_items.iso(NOW + timedelta(seconds=120)))
        before = self.fake.commits(R)
        self.assertEqual(self.run_main("--by", "github", "--check", "--after-claude=odd,lost,gone"),
                         (0, "refused,crashed,odd,lost,stale\n", "earlier=1\nnames=refused,crashed,odd,lost,stale\n"))
        self.assertEqual(self.run_main("--by", "github", "--check")[1], "refused,crashed,odd,lost,stale,pc,late\n")  # without it, all
        self.assertEqual(self.fake.commits(R), before)
    def test_after_claude_with_nothing_seen_or_handed_off(self):
        self.put_item("late")
        self.assertEqual(self.run_main("--by", "github", "--check", "--after-claude="), (0, "\n", "earlier=1\nnames=\n"))
    def test_a_photo_the_claude_pass_could_not_claim_goes_to_e4b(self):
        # GitHub turns a claim down when another write to main lands at that moment: the photo is still waiting, and no
        # push queued a run for it
        self.put_item("a"); self.put_item("b", uploaded_at=queue_items.iso(UPLOADED + timedelta(seconds=1)))
        self.fake.fail_next("PUT", f"/repos/{R}/contents/queue/b/item.json", 409)
        code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=FakeClaude())
        self.assertEqual((code, printed, output), (0, "published: a\nskipped: b\n", "earlier=1\npublished=1\ndone=1\nseen=a,b\n"))
        self.assertEqual(self.run_main("--by", "github", "--check", "--after-claude=a,b")[1], "b\n")
    def test_after_claude_is_for_the_check(self):
        for argv in (("--run", "--after-claude=a"), ("--check", "--ai", "claude", "--after-claude=a")):
            with self.subTest(argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.run_main("--by", "github", *argv)

    # --- Claude too busy to answer: the pass slows down and asks once more ---

    def test_a_photo_claude_was_too_busy_for_is_asked_again_after_a_pause(self):
        self.put_item("a")
        claude = Picky({"a": busy()}, times=1)
        with mock.patch.object(worker, "_pause") as pause:
            code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=claude)
        self.assertEqual((code, printed, output), (0, "published: a\n", "earlier=1\npublished=1\ndone=1\nseen=a\n"))
        self.assertEqual((len(claude.asked), pause.call_args_list), (2, [mock.call(worker.CLAUDE_PAUSE)]))
        self.assertEqual(photolib.find_photo(self.photos(), "a")[1]["ai"]["model"], "claude-opus-5-5")
    def test_too_busy_twice_is_handed_off(self):
        self.put_item("a")
        claude = Picky({"a": busy()})
        with mock.patch.object(worker, "_pause") as pause:
            code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=claude)
        self.assertEqual((code, output, len(claude.asked), pause.call_count), (0, "earlier=1\npublished=0\n", 2, 1))
        self.assertEqual(printed.splitlines(), ["handed off: a", "::warning title=Claude::a: Claude API 요청이 너무 많아요"])
        self.assertEqual((self.item("a")["status"], self.item("a")["error"]), ("waiting", curator.CLAUDE_BUSY))
    def test_other_failures_are_not_asked_again(self):
        self.put_item("a")
        claude = Picky({"a": curator.CLAUDE_NO_ACCESS})
        with mock.patch.object(worker, "_pause") as pause:
            self.run_main("--by", "github", "--run", "--ai", "claude", claude=claude)
        self.assertEqual((len(claude.asked), pause.call_count), (1, 0))
    def test_once_claude_was_too_busy_the_pass_asks_one_photo_at_a_time(self):
        names = [f"p{n}" for n in range(4)]
        for n, name in enumerate(names):
            self.put_item(name, uploaded_at=queue_items.iso(UPLOADED + timedelta(seconds=n)))
        together = threading.Barrier(worker.CLAUDE_AT_ONCE, timeout=5)
        asking, most, lock = [0], [0], threading.Lock()
        class Rushed(FakeClaude):
            """The first three photos are asked for at once and Claude is too busy for all three; then it answers."""
            def __init__(self):
                super().__init__()
                self.tried = set()
            def __call__(self, image, data, grayscale, *, model=None):
                name = Path(image).stem
                with lock:
                    first = name in names[:3] and name not in self.tried
                    self.tried.add(name)
                if first:
                    together.wait()
                    raise busy()
                with lock:
                    asking[0] += 1
                    most[0] = max(most[0], asking[0])
                time.sleep(0.02)  # room for another request to slip in
                with lock:
                    asking[0] -= 1
                return super().__call__(image, data, grayscale, model=model)
        claude = Rushed()
        with mock.patch.object(worker, "_pause") as pause:
            code, printed, output = self.run_main("--by", "github", "--run", "--ai", "claude", claude=claude)
        self.assertEqual((code, printed.splitlines()), (0, [f"published: {name}" for name in names]))
        self.assertEqual((pause.call_count, most[0]), (3, 1))

if __name__ == "__main__":
    unittest.main()
