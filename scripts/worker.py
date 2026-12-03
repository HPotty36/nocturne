"""Worker: takes uploads waiting in queue/, has an AI draft them, and publishes each in one commit.

GitHub Actions (by="github") takes an upload at once: draft.yml runs a Claude pass (the Claude API) and then an
Ollama pass (e4b) for whatever is left. The PC helper (by="pc", the 12B model) takes only an upload nobody took
for queue_items.PC_WAIT_SECONDS. All of them run the same code.
An item is claimed by rewriting its item.json with the file's sha, so of two workers only the first gets it.
Publishing moves the photo blobs out of the queue, adds the photo to src/photos.json and deletes the queue
folder, all in one commit, and only while the claim is still ours; so is recording a failure. A failure that
asking again cannot fix (a photo file is missing or unreadable, the name is taken, an unexpected error after the
claim) is recorded as "failed" for a person to look at; trouble reaching GitHub is not, and the stale rule hands
the item on. When the AI gives up, the worker's ai_failure decides: the e4b pass records "failed" ("fail"); the
Claude pass hands the item off to waiting for the e4b pass of the same run ("handoff"), in a commit without the words
that start draft.yml, and does the same with an unexpected error, so no photo is left stuck by a Claude-side bug;
the PC hands it back to waiting for GitHub and leaves it alone for RELEASE_SKIP_SECONDS ("release").
The PC helper also lets the PC model rewrite text that e4b wrote (upgrade_one, curator.UPGRADE_FROM), never
text by Claude or by the PC model itself, a field a person edited or the room.

    python scripts/worker.py --by github --check [--ai claude]               names this worker may take, comma-separated
    python scripts/worker.py --by github --check --after-claude=a,b         of those, what the e4b pass takes after a Claude pass
    python scripts/worker.py --by github --run [--ai claude] [--only a,b]   processes them all (or only those named)
Both use GITHUB_TOKEN. --ai ollama (the default) drafts with the model from NOCTURNE_MODEL and records an AI
failure; --ai claude drafts with the Claude API (model from NOCTURNE_CLAUDE_MODEL, key from ANTHROPIC_API_KEY),
CLAUDE_AT_ONCE photos at a time until Claude is too busy to answer, then one at a time, asking once more after
CLAUDE_PAUSE for a photo it was too busy for (_Patient). It hands an AI failure off and prints a ::warning line for it,
leaves alone what a Claude pass handed off before, keeps looking until no new upload has landed, and without a key
takes nothing at all. --only takes just the named items that are takeable now (an empty value: none).
When GITHUB_OUTPUT is set, --check writes names=<comma-separated names> (empty when there is nothing to take) and --run
writes published=<count>. A Claude pass that had a key, ended without an error and did not just hand off every photo
it drafted (Claude then looks broken: no credit, a bad key) also writes done=1 and seen=<the names it took up>.
draft.yml then checks with --after-claude=<seen>, so the e4b pass leaves out only an upload waiting untouched that
the pass never saw: it landed after the pass looked for the last time, and the run its push queued has a Claude pass
that drafts it in a moment (e4b would take it only after minutes of getting Ollama ready). What the pass handed off or
could not claim, an older handoff and a claim that died are the e4b pass's. --run exits 0 when every item was
handled, 1 when at least one hit an error (photos it published still count).
"""
import argparse
import concurrent.futures
import contextlib
import logging
import os
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

import curator
import photolib
import queue_items
from github_api import Conflict, GitHub, GitHubError, dump_json

REPO = "HPotty36/nocturne"
DATA = "src/photos.json"
NAME_TAKEN = "같은 이름의 사진이 이미 있어요"
FILES_MISSING = "대기열 사진 파일이 없어요"
UNREADABLE = "사진을 읽을 수 없어요"
CRASHED = "AI 처리 중 문제가 생겼어요"
NO_CLAUDE_KEY = "Claude API 키가 없어서 Claude 단계를 건너뛰어요"
RELEASE_SKIP_SECONDS = 1800  # how long the PC leaves an item alone after handing it back
CLAUDE_AT_ONCE = 3  # photos the Claude pass drafts at the same time (GitHub writes stay one at a time)
CLAUDE_PAUSE = 30  # seconds before the Claude pass asks again for a photo Claude was too busy for (limits are per minute)
AI_FAILURES = ("release", "handoff", "fail")  # what a worker does with an item its AI gave up on
_CLAIMED = {"pc": "PC가 맡음", "github": "GitHub가 맡음"}
_CLAIM_KEYS = ("status", "by", "claimed_at")  # these tell one claim (or its failure record) from another

log = logging.getLogger("nocturne.worker")


def _item_path(name):
    return f"queue/{name}/item.json"


def _same_claim(found, item):
    return isinstance(found, dict) and all(found.get(key) == item[key] for key in _CLAIM_KEYS)


def _find(data, file):
    """The photo entry for `file`, or None if it is not on show."""
    try:
        return photolib.find_photo(data, file)[1]
    except photolib.PhotoError:
        return None


def _handed_off_by_claude(item):
    """Did a Claude pass hand this item off? Its note is then a Claude failure, or CRASHED: only a handoff leaves that on
    a waiting item (a crash anywhere else records "failed"; every claim and the admin page's 다시 시도 clear error)."""
    error = item.get("error")
    return item["status"] == "waiting" and (error == CRASHED or curator.is_claude_failure(error))


def _usable(item, now, by):
    """Can a worker judge this item.json at all: an object whose status and times can be read?"""
    if not isinstance(item, dict):
        return False
    try:
        queue_items.can_take(item, now, by)
        queue_items.parse_iso(item["uploaded_at"])  # the order the queue is taken in
    except (KeyError, TypeError, ValueError):
        return False
    return True


class Worker:
    def __init__(self, gh, *, by, model, workdir, drafter=curator.draft,
                 now_fn=lambda: datetime.now(timezone.utc), pc_model=curator.DEFAULT_MODEL, ai_failure=None):
        """ai_failure: "release", "handoff" or "fail" (see AI_FAILURES); None is "release" for the PC, "fail" for GitHub."""
        if ai_failure is not None and ai_failure not in AI_FAILURES:
            raise ValueError(f"ai_failure는 release, handoff, fail 중 하나여야 해요: {ai_failure!r}")
        self.gh, self.by, self.model, self.workdir = gh, by, model, Path(workdir)
        self.drafter, self.now_fn, self.pc_model, self.ai_failure = drafter, now_fn, pc_model, ai_failure
        self.skip = set()  # photos whose upgrade failed in this round; the PC helper clears it for the next round
        self.upgrade_file = None  # the photo upgrade_one is working on, so a caller can tell which one an error was about
        self.released = {}  # queue items this worker handed back after its AI gave up -> when; left alone for a while
        self.handoffs = {}  # queue items this worker handed off to the next pass -> why (the error written in item.json)
        self._items = {}   # queue folder -> (folder sha, its item.json or None), so an unchanged item is not read again
        # GitHub writes go one at a time, also while several photos are drafted at once (main, the Claude pass):
        # commits made side by side on main would only push each other off and start over
        self._writing = threading.Lock()

    # --- the queue ---

    def takeable(self):
        """Names of the queue items this worker may claim now, oldest upload first.

        An item.json that cannot be read (not JSON, not an object, no readable status or times) is skipped and logged
        once; the admin page shows it as "확인할 수 없는 항목", to be thrown away there.
        """
        folders = {e["name"]: e["sha"] for e in self.gh.list_dir(REPO, "queue") if e["type"] == "dir"}
        for gone in self._items.keys() - folders.keys():
            del self._items[gone]
        now, found = self.now_fn(), []
        for name, when in list(self.released.items()):
            if (now - when).total_seconds() >= RELEASE_SKIP_SECONDS:
                del self.released[name]
        for name, sha in folders.items():
            if name not in self._items or self._items[name][0] != sha:
                item = self._read_item(name, now)
                if item is False:
                    log.warning("대기열: queue/%s/item.json을 읽을 수 없어서 건너뛰어요 (관리 페이지에서 버릴 수 있어요)", name)
                self._items[name] = (sha, item or None)
            item = self._items[name][1]
            if item and name not in self.released and self._may_take(item, now):
                found.append((item["uploaded_at"], name))
        return [name for _, name in sorted(found)]

    def for_e4b_after_claude(self, name, seen):
        """Should the e4b pass that follows a Claude pass take queue item `name`, as takeable() last read it? `seen`: the
        names that Claude pass took up. Not an upload waiting untouched that the pass never saw: it landed after the pass
        looked for the last time (or a person's 다시 시도 came then), and the push that brought it queued a run whose
        Claude pass drafts it. Everything else is: what the pass handed off (whatever its note says) or could not claim,
        what an earlier Claude pass handed off, a claim that died."""
        item = self._items.get(name, (None, None))[1]
        return bool(item) and (name in seen or item["status"] != "waiting" or _handed_off_by_claude(item))

    def _may_take(self, item, now):
        """queue_items.can_take, except that the Claude pass (handoff mode) leaves alone an item a Claude pass handed off
        before: asking Claude again would most likely fail the same way, and cost again. The e4b pass and the PC take it;
        the admin page's 다시 시도 clears error, so a person's retry reaches Claude again."""
        if not queue_items.can_take(item, now, self.by):
            return False
        return not (self._ai_failure_mode() == "handoff" and _handed_off_by_claude(item))

    def _read_item(self, name, now):
        """item.json of a queue folder; None when there is none, False when it cannot be read or judged."""
        try:
            got = self.gh.get_json(REPO, _item_path(name))
        except ValueError:  # not UTF-8 JSON; a GitHubError is not a ValueError and passes
            return False
        if got is None:
            return None
        return got[0] if _usable(got[0], now, self.by) else False

    def process(self, name):
        """Claim one queue item, draft it and publish it: "published", "failed" (recorded in item.json), "released" or
        "handed off" (the AI gave up; back to waiting, see ai_failure) or "skipped".

        Once the item is claimed, an unexpected error (a malformed model reply, a bug) is logged with its traceback and
        recorded as a failure: left claimed, the item would be claimed again after STALE_SECONDS and fail the same
        way forever. In handoff mode (the Claude pass) it is handed off instead, so that a Claude-side bug (an SDK
        that changed, an odd response) leaves the photo to the e4b pass, not stuck as failed. Trouble with GitHub is
        raised instead; the stale rule hands the item on.
        """
        try:
            found = self.gh.get_json(REPO, _item_path(name))
        except ValueError:  # not JSON: nothing a worker can take
            return "skipped"
        now = self.now_fn()
        if found is None or not _usable(found[0], now, self.by) or not self._may_take(found[0], now):
            return "skipped"
        claimed = queue_items.claim(found[0], self.by, now)
        if not self._claim(name, claimed, found[1]):
            return "skipped"
        try:
            return self._publish(name, claimed)
        except GitHubError:
            raise
        except Exception:
            log.exception("대기열: %s 처리 중 오류", name)
            if self._ai_failure_mode() == "handoff":
                return self._handoff(name, claimed, CRASHED)
            return self._fail(name, claimed, CRASHED)

    def _ai_failure_mode(self):
        """"release", "handoff" or "fail". Decided when it is needed, not when the worker was made: the default
        follows `by` ("release" for the PC, "fail" for GitHub)."""
        return self.ai_failure or ("release" if self.by == "pc" else "fail")

    def _publish(self, name, claimed):
        """Draft a claimed item and publish it in one commit (or record why not)."""
        redraft = claimed["kind"] == "redraft"
        blobs = {e["name"]: e["sha"] for e in self.gh.list_dir(REPO, f"queue/{name}") if e["type"] == "file"}
        if not redraft and not {"full.jpg", "thumb.jpg"} <= blobs.keys():
            return self._fail(name, claimed, FILES_MISSING)
        data = self.gh.get_json(REPO, DATA)[0]
        asked = _find(data, claimed["file"]) if redraft else None  # the texts the redraft request replaces
        try:
            if redraft:
                draft = self._draft(f"photos/thumb/{claimed['file']}.jpg", name, data, None, self.model)
            else:
                draft = self._draft(f"queue/{name}/thumb.jpg", name, data, claimed["grayscale"], self.model)
        except curator.CuratorError as err:
            mode = self._ai_failure_mode()
            if mode == "release":  # the PC: GitHub may manage it
                return self._release(name, claimed, str(err))
            if mode == "handoff":  # the Claude pass: the e4b pass of the same run may manage it
                return self._handoff(name, claimed, str(err))
            return self._fail(name, claimed, str(err))  # the e4b pass: left for a person
        except OSError:  # Pillow cannot read the picture
            return self._fail(name, claimed, UNREADABLE)
        except GitHubError as err:
            if err.status != 404:
                raise  # trouble reaching GitHub passes; the stale rule hands the item on
            if not redraft:
                return self._fail(name, claimed, FILES_MISSING)
            draft = None  # the photo was taken down meanwhile; only its queue entry is left to remove

        def build(read_json):
            if not _same_claim(read_json(_item_path(name)), claimed):
                return {}  # no longer ours: taken over after STALE_SECONDS, or already gone
            current = read_json(DATA)
            changes = {f"queue/{name}/{file}": None for file in blobs}
            if not redraft:
                if name in photolib.listed(current):
                    raise photolib.PhotoError(NAME_TAKEN)
                entry = {"file": name, "title": draft["title"], "alt": draft["alt"],
                         "title_en": draft["title_en"], "alt_en": draft["alt_en"]}
                entry.update({key: claimed[key] for key in ("date", "camera") if claimed.get(key)})
                entry["ai"] = photolib.ai_entry(draft["model"], draft["confidence"])
                photolib.add_photo(current, draft["room"], entry)  # PhotoError if the room is gone
                changes[f"photos/full/{name}.jpg"] = {"sha": blobs["full.jpg"]}
                changes[f"photos/thumb/{name}.jpg"] = {"sha": blobs["thumb.jpg"]}
            else:
                photo = _find(current, claimed["file"]) if draft and asked else None
                # Only a text that is still the one the request was made for is replaced. A text a person saved
                # meanwhile differs from it (and has left ai.fields), so it is theirs: not replaced, not marked as AI text.
                fields = [f for f in photolib.AI_FIELDS if photo and photo.get(f) == asked.get(f)]
                if not fields:
                    return changes  # taken down, or a person changed all four texts meanwhile: only the queue entry goes
                if photo.get("ai"):
                    photo["ai"]["fields"] = []
                photolib.apply_ai_text(photo, draft, draft["model"], fields)
            changes[DATA] = photolib.dumps_data(current)
            return changes

        if redraft:
            message = f"AI 설명 다시 쓰기: {draft['title'] if draft else claimed['file']}"
        else:
            message = f"사진 게시: {draft['title']}"
        try:
            published = self._commit(message, build)
        except photolib.PhotoError as err:  # the name is taken, or the drafted room is gone
            return self._fail(name, claimed, str(err))
        return "published" if published else "skipped"

    def _claim(self, name, claimed, sha):
        """Write our claim over item.json's `sha`, so that any change since makes it fail. True if it is ours.

        When every try of the write lost its connection, it may still have landed: the file is read back, and if it
        holds our claim the item is ours.
        """
        path = _item_path(name)
        try:
            with self._writing:
                self.gh.put_json(REPO, path, claimed, sha=sha, message=f"대기열: {name} {_CLAIMED[self.by]}")
            return True
        except Conflict:
            return False
        except GitHubError as err:
            if err.status != 0:
                raise
        found = self.gh.get_json(REPO, path)
        return bool(found) and _same_claim(found[0], claimed)

    def _fail(self, name, claimed, error):
        """Record the failure in item.json, in a commit made only while the item still holds our claim.

        A contents write with the claim's sha is not used: if another worker has published the item meanwhile,
        it might bring back a lone item.json.
        """
        path = _item_path(name)

        def build(read_json):
            if not _same_claim(read_json(path), claimed):
                return {}
            return {path: dump_json(queue_items.fail(claimed, error))}

        if self._commit(f"대기열: {name} AI 실패", build) is None:
            log.warning("대기열: %s 실패를 기록하지 않았어요 (다른 쪽이 맡았거나 이미 없음): %s", name, error)
        return "failed"

    def _release(self, name, claimed, note):
        """Hand the item back to waiting (`note` kept in error) and leave it alone for RELEASE_SKIP_SECONDS so the
        other worker gets it. "released", or "skipped" if it was no longer ours. The message says 다시 시도, which
        starts draft.yml."""
        if not self._hand_back(name, claimed, note, f"대기열: {name} 다시 시도 (PC AI 실패)"):
            return "skipped"
        self.released[name] = self.now_fn()
        return "released"

    def _handoff(self, name, claimed, note):
        """Hand the item off to waiting (`note` kept in error) for the next pass of the same run (Claude -> e4b).
        "handed off", or "skipped" if it was no longer ours. The message has neither 올림 nor 다시 시도, as a guard:
        pushed with GITHUB_TOKEN it cannot start draft.yml anyway, but with another token either word would, only to
        fail the same way. The next pass must take the item; only a later Claude pass leaves it alone (_may_take)."""
        if not self._hand_back(name, claimed, note, f"대기열: {name} Claude 실패, Ollama로 넘김"):
            return "skipped"
        self.handoffs[name] = note
        return "handed off"

    def _hand_back(self, name, claimed, note, message):
        """Write the item back to waiting in a commit made only while it holds our claim. True if it was written."""
        path = _item_path(name)

        def build(read_json):
            if not _same_claim(read_json(path), claimed):
                return {}
            return {path: dump_json(queue_items.release(claimed, note))}

        if self._commit(message, build) is None:
            log.warning("대기열: %s 돌려놓지 않았어요 (다른 쪽이 맡았거나 이미 없음): %s", name, note)
            return False
        return True

    def _commit(self, message, build):
        """gh.commit_files on the repository, one write at a time (see _writing)."""
        with self._writing:
            return self.gh.commit_files(REPO, message, build)

    def _draft(self, source, stem, data, grayscale, model):
        """Draft from the repository image `source`, copied to workdir/<stem>.jpg while the model looks at it.
        grayscale None: judge it from the image."""
        raw = self.gh.get_bytes(REPO, source)
        self.workdir.mkdir(parents=True, exist_ok=True)
        image = self.workdir / f"{stem}.jpg"
        try:
            image.write_bytes(raw)
            if grayscale is None:
                with Image.open(image) as im:
                    grayscale = photolib.is_grayscale(im)
            return self.drafter(image, data, grayscale, model=model)
        finally:
            image.unlink(missing_ok=True)

    # --- upgrades: the PC model rewrites what e4b wrote ---

    def upgrade_one(self):
        """Rewrite the AI text of the first photo that needs it: ("upgraded" | "failed" | "changed", file), or None.

        A photo needs it while some of its text is still by a model in curator.UPGRADE_FROM (e4b); text by Claude or
        by the PC model is left alone. Only the fields still listed in ai.fields when the commit is made are replaced;
        the room and the confidence stay. "changed": by then a person had edited the photo (or taken it down), so
        nothing was written.
        """
        self.upgrade_file = None
        data = self.gh.get_json(REPO, DATA)[0]
        target = next((photo for room in data["rooms"] for photo in room["photos"]
                       if photolib.needs_upgrade(photo, curator.UPGRADE_FROM) and photo["file"] not in self.skip), None)
        if target is None:
            return None
        file = self.upgrade_file = target["file"]
        try:
            draft = self._draft(f"photos/thumb/{file}.jpg", file, data, None, self.pc_model)
        except (curator.CuratorError, GitHubError, OSError) as err:
            if isinstance(err, GitHubError) and err.status != 404:
                raise
            log.info("다듬기 실패 %s: %s", file, err)
            self.skip.add(file)
            return ("failed", file)

        def build(read_json):
            current = read_json(DATA)
            photo = _find(current, file)
            if photo is None or not photolib.needs_upgrade(photo, curator.UPGRADE_FROM):
                return {}
            photolib.apply_ai_text(photo, draft, draft["model"], list(photo["ai"]["fields"]))
            return {DATA: photolib.dumps_data(current)}

        title = draft["title"] if "title" in target["ai"]["fields"] else target["title"]
        if self._commit(f"AI 설명 개선: {title}", build) is None:
            return ("changed", file)
        return ("upgraded", file)


def _pause(seconds):
    time.sleep(seconds)


class _Patient:
    """The Claude pass's drafter around curator.claude_draft. Several photos are asked for at once (main's pool) until
    Claude is too busy to answer (CuratorError.busy: a rate limit or an overload, after the SDK's own retries). From then
    on the pass asks for one photo at a time, and a photo Claude was too busy for is asked for once more after a pause
    of CLAUDE_PAUSE (no new request starts meanwhile); only when that fails too is it given up (handed off to e4b).
    Any other failure is given up at once."""

    def __init__(self, draft):
        self.draft = draft
        self._busy = threading.Event()  # set once Claude was too busy: one request at a time from then on
        self._one = threading.Lock()

    def __call__(self, *args, **kwargs):
        for again in (False, True):
            with self._one if self._busy.is_set() else contextlib.nullcontext():
                if again:
                    _pause(CLAUDE_PAUSE)
                try:
                    return self.draft(*args, **kwargs)
                except curator.CuratorError as err:
                    if again or not err.busy:
                        raise
                    self._busy.set()


# --- command line, for GitHub Actions -----------------------------------------------------------------------

def _command_data(text):
    """`text` escaped as the message of a GitHub Actions workflow command (::warning ...::<message>): one line."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _set_output(**values):
    """Hand values to later workflow steps (steps.<id>.outputs.<key>) when running in GitHub Actions."""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.writelines(f"{key}={value}\n" for key, value in values.items())


def main(argv=None):
    """--check: print the names this worker may take, comma-separated, and write names=<them> (empty when there
    are none) to GITHUB_OUTPUT. --run: process them all and write published=<count>, even when something crashed
    on the way. Exit 0 when every item was handled, 1 when at least one hit an error; published photos still count.
    --ai claude: draft with the Claude API (_Patient) and hand an AI failure off to the next pass, with a ::warning line
    for the run's page, and look again after each round for uploads that landed meanwhile; then, unless an item hit an
    error or every photo drafted was handed off, write done=1 and seen=<the names taken up>. Without ANTHROPIC_API_KEY
    say so, take nothing, write names= or published=0 and exit 0.
    --only (with --run): take only those names. --after-claude=<seen> (with --check): what the e4b pass takes after
    that Claude pass (Worker.for_e4b_after_claude).
    """
    parser = argparse.ArgumentParser(description="대기열의 사진을 AI 초안으로 바로 게시해요 (GitHub Actions용).")
    parser.add_argument("--by", choices=("pc", "github"), required=True, help="맡는 쪽")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true", help="맡을 수 있는 항목 이름을 쉼표로 출력")
    action.add_argument("--run", action="store_true", help="맡을 수 있는 항목을 모두 처리")
    parser.add_argument("--ai", choices=("claude", "ollama"), default="ollama",
                        help="초안을 쓰는 AI (claude: 실패한 사진은 다음 단계의 Ollama로 넘김)")
    parser.add_argument("--only", metavar="NAMES", help="--run에서 이 이름들(쉼표로 구분)만 처리 (빈 값이면 아무것도 안 함)")
    parser.add_argument("--after-claude", metavar="NAMES",
                        help="--check에서 Claude 단계가 끝까지 돈 뒤 e4b 단계가 맡을 것만: 그 단계가 맡았던 사진 이름들(쉼표로 구분, "
                             "seen=)을 주면, 그 단계가 보지 못한 채 기다리는 새 사진은 뺀다")
    args = parser.parse_args(argv)
    if args.only is not None and not args.run:
        parser.error("--only는 --run과 함께 써요")
    if args.after_claude is not None and (not args.check or args.ai == "claude"):
        parser.error("--after-claude는 --check와 함께, --ai claude 없이 써요")
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        parser.error("GITHUB_TOKEN이 없어요")
    if args.ai == "claude":
        if not os.environ.get("ANTHROPIC_API_KEY"):  # not set, or empty: a secret that does not exist reads as ""
            print(NO_CLAUDE_KEY)
            _set_output(**({"names": ""} if args.check else {"published": 0}))
            return 0
        options = {"model": curator.claude_model_name(), "drafter": curator.claude_draft, "ai_failure": "handoff"}
    else:
        options = {"model": curator.model_name()}
    names_in = lambda text: {name.strip() for name in text.split(",") if name.strip()}
    only = None if args.only is None else names_in(args.only)
    with tempfile.TemporaryDirectory(prefix="nocturne-") as tmp:
        worker = Worker(GitHub(token), by=args.by, workdir=tmp, **options)
        if args.check:
            names = worker.takeable()
            if args.after_claude is not None:
                seen = names_in(args.after_claude)
                names = [name for name in names if worker.for_e4b_after_claude(name, seen)]
            print(",".join(names))
            _set_output(names=",".join(names))
            return 0
        published, broken, seen = 0, False, []
        # Claude answers several photos at once about as fast as one; Ollama on one runner only gets slower per photo
        at_once = CLAUDE_AT_ONCE if args.ai == "claude" else 1
        if args.ai == "claude":
            worker.drafter = _Patient(worker.drafter)
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=at_once)
        try:
            # The Claude pass looks again after each round, so a photo uploaded while it runs is Claude's too (the admin
            # page commits a batch one photo at a time). Each item is taken at most once per pass, so the loop ends.
            # The Ollama pass takes one round: draft.yml gives it, with --only, what was left when the check ran.
            # A round's photos are drafted side by side (at_once) and reported in upload order.
            while names := [name for name in worker.takeable() if name not in seen and (only is None or name in only)]:
                seen += names
                for name, run in [(name, pool.submit(worker.process, name)) for name in names]:
                    try:
                        result = run.result()
                    except GitHubError as err:  # the item waits for the stale rule; the others still get their turn
                        print(f"error: {name}: {err}", file=sys.stderr)
                        broken = True
                        continue
                    except Exception as err:  # any other crash that got out of process: the others still get their turn
                        print(f"error: {name}: {type(err).__name__}: {err}", file=sys.stderr)
                        traceback.print_exc()
                        broken = True
                        continue
                    print(f"{result}: {name}")
                    if result == "handed off":  # on the run's page, so a broken key or used-up credit does not go unseen
                        print(f"::warning title=Claude::{_command_data(f'{name}: {worker.handoffs[name]}')}")
                    published += result == "published"
                if args.ai != "claude":
                    break
        finally:
            pool.shutdown(wait=True, cancel_futures=True)  # one not started is left untouched; none is left half done
            _set_output(published=published)  # the site rebuild step needs it even after a crash
        # The check for the e4b pass may then leave a fresh upload to the next run's Claude pass. Not when Claude only
        # handed off (no credit, a bad key): that pass would fail too, after this run's e4b pass, and ready Ollama again.
        if args.ai == "claude" and not broken and (published or not worker.handoffs):
            _set_output(done=1, seen=",".join(seen))
        return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
