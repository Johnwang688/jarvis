"""The v3 HUD's exact routes and browser owner identity rule."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from email import errors as header_errors
from functools import partial
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING

from jarvis import config

from .approvals import ApprovalConflict
from .chat import ChatBusy, ChatInboxFull
from .computer import ComputerDrive, ComputerError

if TYPE_CHECKING:
    from .chat import ChatService
    from .feed import Feed
    from .proposals import ProposalStore
    from .skill_store import SkillStore
    from .vault import Vault
    from .work import Ledger, Registry, WorkService


MAX_BODY = 64 * 1024
FEED_LOCK_TIMEOUT = 2.0
WORK_THREAD_CAP = 50
WORK_SHOW_TIMEOUT = 8.0
_WORK_SEND_MAX_BYTES = 8192
_PROPOSAL_REF = re.compile(r"[0-9a-f]{32}:[0-9a-f]{64}")
_VAULT_REVISION = re.compile(r"[0-9a-f]{64}")
_VAULT_CHANGED = "Memory changed. Reload it before saving."
_VAULT_NOT_FOUND = "Memory entry was not found."
_MALFORMED_HEADERS = (
    header_errors.FirstHeaderLineIsContinuationDefect,
    header_errors.InvalidHeaderDefect,
    header_errors.MisplacedEnvelopeHeaderDefect,
    header_errors.MissingHeaderBodySeparatorDefect,
)


@dataclass(frozen=True)
class Route:
    handler: Callable[..., tuple[int, object]]
    owner: bool = field(default=True, kw_only=True)
    with_error_detail: bool = field(default=False, kw_only=True)
    with_feed: bool = field(default=False, kw_only=True)
    with_chat: bool = field(default=False, kw_only=True)
    with_data_dir: bool = field(default=False, kw_only=True)
    with_work: bool = field(default=False, kw_only=True)
    with_work_service: bool = field(default=False, kw_only=True)
    with_vault: bool = field(default=False, kw_only=True)
    with_skills: bool = field(default=False, kw_only=True)
    with_proposals: bool = field(default=False, kw_only=True)
    with_voice_helper: bool = field(default=False, kw_only=True)
    with_voice_panel: bool = field(default=False, kw_only=True)
    with_computer: bool = field(default=False, kw_only=True)
    with_bridge_start: bool = field(default=False, kw_only=True)

    def run(self, body: dict | None, get_feed: Callable[[], Feed],
            chat: ChatService | None = None, *, data_dir: Path | None = None,
            get_work: Callable[[], tuple[Registry, Ledger]] | None = None,
            get_work_service: Callable[[], WorkService] | None = None,
            get_vault: Callable[[], Vault] | None = None,
            get_skills: Callable[[], SkillStore] | None = None,
            get_proposals: Callable[[], ProposalStore] | None = None,
            voice_helper: Callable | None = None,
            voice_panel: Callable | None = None,
            computer: ComputerDrive | None = None,
            bridge_start: Callable[[], tuple[int, object]] | None = None) -> tuple[int, object]:
        if self.with_bridge_start:
            return self.handler(body, bridge_start)
        if self.with_computer:
            return self.handler(body, computer)
        if self.with_voice_panel:
            return self.handler(body, voice_panel)
        if self.with_voice_helper:
            return self.handler(body, voice_helper)
        if self.with_work:
            return self.handler(body, get_work)
        if self.with_work_service:
            return self.handler(body, get_work_service)
        if self.with_vault:
            return self.handler(body, get_vault)
        if self.with_skills:
            return self.handler(body, get_skills)
        if self.with_data_dir:
            return self.handler(body, data_dir)
        if self.with_chat:
            try:
                return self.handler(body, chat)
            except ChatInboxFull:
                return 429, {"error": "The chat steering queue is full."}
            except ChatBusy:
                return 409, {"error": "Chat is busy."}
        if not self.with_feed:
            return self.handler(body)
        from .feed import BriefNotFound, FeedBusy, FeedError

        try:
            if self.with_proposals:
                return self.handler(body, get_feed(), get_proposals)
            return self.handler(body, get_feed())
        except FeedBusy:
            return 503, {"error": "Feed is busy."}
        except BriefNotFound:
            return 404, {"error": "Brief not found."}
        except FeedError:
            return 400, {"error": "Feed operation refused."}


def _feed_snapshot(body, feed):
    return 200, feed.snapshot()


def _proposal_details(body, feed, get_proposals):
    from .approval_card import build_card
    from .proposals import ProposalError, action_sha256
    from .work import WorkError

    if body.keys() != {"id"} or not isinstance(body["id"], str):
        return 400, {"error": "Expected a brief ID."}
    bid = body["id"]
    reference = feed.get(bid)["proposal_id"]
    if reference is None:
        return 404, {"error": "Proposal not found."}

    conflict = 409, {"error": "Proposal changed."}
    pid, separator, digest = reference.partition(":")
    if not separator:
        return conflict
    try:
        proposal = get_proposals().get(pid)
    except ProposalError:
        return 503, {"error": "Proposal store unavailable."}
    if proposal is None:
        return 404, {"error": "Proposal not found."}
    try:
        if proposal["brief_id"] != bid or action_sha256(proposal) != digest:
            return conflict
    except ProposalError:
        return conflict

    result = {key: proposal[key] for key in ("kind", "level", "why", "tainted", "state")}
    result["basis"] = [{"type": ref["type"], "id": ref["id"]} for ref in proposal["basis"]]
    result["action"] = None
    action = proposal["action"]
    if action is not None:
        tool = action["tool"]
        try:
            card = build_card(tool, action["args"], action["preview"])
        except (AttributeError, KeyError, TypeError, ValueError, WorkError):
            return 422, {"error": "Proposal details unavailable."}
        result["action"] = {"tool": tool, "card": card}
    return 200, {"proposal": result}


def _work_snapshot(body, get_work):
    """Read recorded work. Starting, steering, watching and T3 calls are out of scope."""
    from .work import WorkError, digest_kind

    try:
        registry, ledger = get_work()
        projects = registry.list()
        threads = ledger.threads()
    except WorkError:
        return 503, {"error": "Service Unavailable"}

    projects = sorted(projects, key=lambda project: project.name)[:32]
    # Closed digests stay in the ledger but leave the owner's lists.
    threads = sorted((thread for thread in threads if not thread.closed),
                     key=lambda thread: thread.started_at, reverse=True)[:WORK_THREAD_CAP]
    return 200, {
        "projects": [{"name": project.name} for project in projects],
        "threads": [
            {
                "thread_id": thread.thread_id,
                "project": thread.project,
                "title": thread.title,
                "message": thread.message,
                "digest": digest_kind(thread) is not None,
                "status": thread.status,
                "waiting_on_owner": thread.waiting_on_owner,
                "started_at": thread.started_at,
                "updated_at": thread.updated_at,
            }
            for thread in threads
        ],
    }


def _work_close(body, get_work):
    """Close one digest. Only the owner's list changes: the T3 thread and the ledger stay."""
    from .work import WorkError, digest_kind

    thread_id = _string_field(body, "thread_id")
    if thread_id is None:
        return 400, {"error": "Expected a thread ID."}
    try:
        _, ledger = get_work()
        thread = next((thread for thread in ledger.threads() if thread.thread_id == thread_id), None)
        if thread is None:
            return 404, {"error": "Work thread not found."}
        if digest_kind(thread) is None:
            return 409, {"error": "Only digests can be closed."}
        if not thread.closed:
            ledger.record_close(thread_id, at=time.time())
    except WorkError:
        return 503, {"error": "Service Unavailable"}
    return 200, {"closed": True}


def _string_field(body, key):
    if isinstance(body, dict) and body.keys() == {key} and isinstance(body[key], str):
        return body[key]
    return None


def _work_thread(service, thread_id):
    return next((thread for thread in service.threads() if thread.thread_id == thread_id), None)


def _work_error(exc, unavailable):
    from .t3_client import T3Error

    # WorkService wraps T3Error in WorkError while retaining the exception context.
    t3_error = exc if isinstance(exc, T3Error) else exc.__cause__ or exc.__context__
    if isinstance(t3_error, T3Error) and t3_error.kind == "missing":
        return 503, {"error": "T3 is unavailable."}
    return 502, {"error": unavailable}


def _work_show(body, get_work_service):
    from jarvis.untrusted import strip_invisible
    from .t3_client import T3Error
    from .work import WorkError

    thread_id = _string_field(body, "thread_id")
    if thread_id is None:
        return 400, {"error": "Expected a thread ID."}

    try:
        service = get_work_service()
        thread = _work_thread(service, thread_id)
        if thread is None:
            return 404, {"error": "Work thread not found."}
        state = service.show(thread_id, messages=6)
    except (WorkError, T3Error) as exc:
        return _work_error(exc, "Work detail is unavailable.")

    return 200, {
        "thread_id": state.thread_id,
        "status": state.status,
        "waiting_on_owner": state.waiting_on_owner,
        "pending_requests": state.pending_requests,
        "provider": state.provider,
        "model": state.model,
        "run_count": state.run_count,
        "settled_at": state.settled_at,
        "branch": thread.branch if thread.branch is not None else None,
        "started_at": thread.started_at,
        "title": thread.title,
        "project": thread.project,
        "drive": thread.drive,
        "messages": [{"role": role,
                      "text": strip_invisible(text)[:4096]}
                     for role, text in state.messages],
    }


def _work_send(body, get_work_service):
    from .t3_client import T3Error
    from .work import WorkError

    if (not isinstance(body, dict) or body.keys() != {"thread_id", "text"}
            or not all(isinstance(value, str) for value in body.values())):
        return 400, {"error": "Expected a thread ID and reply text."}
    thread_id, text = body["thread_id"], body["text"]
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return 400, {"error": "Reply text must be valid UTF-8."}
    if not text.strip() or size > _WORK_SEND_MAX_BYTES:
        return 400, {"error": "Reply text must contain content and be at most 8192 UTF-8 bytes."}

    try:
        service = get_work_service()
        thread = _work_thread(service, thread_id)
        if thread is None:
            return 404, {"error": "Work thread not found."}
        if thread.drive or thread.message:
            return 409, {"error": "Replies are unavailable for drive and message threads."}
        run = service.send(thread_id, text)
    except (WorkError, T3Error) as exc:
        return _work_error(exc, "Work reply could not be sent.")
    return 200, {"status": run.status}


def _vault_location(location):
    return {"ref": location.ref, "kind": location.kind, "name": location.name}


def _vault_list(body, get_vault):
    from .vault import VaultError, safe_summary

    try:
        vault = get_vault()
        rows = vault.entries()
        refs = {location.ref for location, _ in rows}
        for ref in ("USER", "commitments"):
            if ref not in refs:
                try:
                    entry = vault.read(ref)
                except (FileNotFoundError, VaultError):
                    continue
                rows.append((entry.location, entry))
    except (OSError, VaultError):
        return 503, {"error": "Vault is unavailable."}

    entries = []
    for location, entry in rows:
        row = dict(_vault_location(location), readable=entry is not None)
        if entry is not None:
            row.update(description=safe_summary(entry.description),
                       updated=entry.updated, status=entry.status)
        entries.append(row)
    return 200, {"entries": entries}


def _vault_read(body, get_vault):
    from .vault import VaultError

    ref = _string_field(body, "ref")
    if ref is None:
        return 400, {"error": "Expected a vault reference."}
    try:
        entry = get_vault().read(ref)
    except (VaultError, FileNotFoundError, UnicodeError):
        return 404, {"error": "Vault entry not found."}
    except OSError:
        return 503, {"error": "Vault is unavailable."}
    return 200, _vault_entry(entry)


def _vault_revision(entry):
    # A root entry synthesized by Vault.read has no on-disk revision.
    return sha256(entry.revision or b"").hexdigest()


def _vault_entry(entry):
    return dict(
        _vault_location(entry.location),
        description=entry.description,
        source=entry.source,
        updated=entry.updated,
        status=entry.status,
        replaced_by=entry.replaced_by,
        body=entry.body,
        revision=_vault_revision(entry),
    )


def _vault_write_error(exc):
    # Cap errors append an inventory with entry descriptions. Return the cap message alone.
    message = str(exc).partition("\n")[0]
    if message.startswith("Memory entry changed "):
        return 409, {"error": _VAULT_CHANGED}
    if message.startswith("Memory scanner blocked content ("):
        return 422, {"error": message}
    return 400, {"error": message}


def _vault_write(body, get_vault, *, archive):
    from .vault import VaultError

    fields = {"ref", "revision"} if archive else {"ref", "revision", "body"}
    if (not isinstance(body, dict)
            or (body.keys() != fields and not (archive and body.keys() == fields | {"replaced_by"}))
            or not all(isinstance(value, str) for value in body.values())):
        return 400, {"error": "Expected a vault reference, revision and valid write fields."}
    ref, revision = body["ref"], body["revision"]
    if not _VAULT_REVISION.fullmatch(revision):
        return 400, {"error": "Expected a 64-character lowercase hexadecimal revision."}

    try:
        vault = get_vault()
        entry = vault.read(ref)
    except VaultError as exc:
        if str(exc) == _VAULT_NOT_FOUND:
            return 404, {"error": "Vault entry not found."}
        return _vault_write_error(exc)
    except (FileNotFoundError, UnicodeError):
        return 404, {"error": "Vault entry not found."}
    except OSError:
        return 503, {"error": "Vault is unavailable."}

    if revision != _vault_revision(entry):
        return 409, {"error": _VAULT_CHANGED}
    if archive and not entry.location.folder:
        return 400, {"error": "This fixed vault entry cannot be archived."}
    if archive and body.get("replaced_by"):
        # Only an active entry in a folder can replace another: Vault.archive would accept a
        # fixed root entry (USER, commitments) and write a replaced_by its parser then rejects.
        try:
            replacement = vault.read(body["replaced_by"])
        except (VaultError, FileNotFoundError, UnicodeError):
            return 400, {"error": "Choose an active memory entry as the replacement."}
        except OSError:
            return 503, {"error": "Vault is unavailable."}
        # The vault stores only the replacement's name, so it must share the source's folder
        # (same kind) or the reference becomes ambiguous.
        if (replacement.location.folder != entry.location.folder or replacement.status != "active"
                or replacement.location == entry.location):
            return 400, {"error": "Choose an active memory entry of the same kind as the replacement."}

    expected = (entry.location, entry.revision)
    # Hand Vault.archive the replacement's full ref, not the bare name the owner sent: a bare
    # name is looked up again in every folder under the lock and could match another folder's
    # entry if writes land in between. A replacement that went away since is a 409 below.
    # Its revision is checked under the lock too, so an entry archived and recreated at the same
    # ref in between is a conflict rather than a silent link to different content.
    chosen = archive and bool(body.get("replaced_by"))
    replaced_by = replacement.location.ref if chosen else ""
    replacement_expected = (replacement.location, replacement.revision) if chosen else None
    try:
        if archive:
            vault.archive(entry.location.ref, replaced_by, expected=expected,
                          replacement_expected=replacement_expected)
            return 200, {"archived": ref}
        if body["body"] != entry.body:
            entry, _ = vault.patch(entry.location.ref, old=entry.body, new=body["body"],
                                   reads={entry.location: entry.revision}, expected=expected)
    except VaultError as exc:
        if str(exc) == _VAULT_NOT_FOUND:
            # The entry went away after the revision check (another tab saved or archived it).
            return 409, {"error": _VAULT_CHANGED}
        return _vault_write_error(exc)
    except UnicodeError:
        return 400, {"error": "Memory content must be valid UTF-8."}
    except OSError:
        return 503, {"error": "Vault is unavailable."}
    return 200, _vault_entry(entry)


def _skills_list(body, get_skills):
    from jarvis.tools.secrets import is_credential_name
    from .skill_curator import _STATE, _activity, _state
    from .skill_store import _MAIN, _USAGE, _header, _read, _usage

    try:
        store = get_skills()
        skills = []
        # SkillStore.records() opens an initializing operation, which runs link recovery; viewing
        # the list must never install or repair a provider skill link, so skip initialization.
        with store._operation(initialize=False) as op:
            if op.root_fd is None:
                return 200, {"skills": skills}
            applied = {}
            for row in op.records(visible_only=True):
                if op.status(row) == "applied" and not is_credential_name(row["skill"]):
                    applied[row["id"]] = row
            _, lives = _activity(applied)
            data, _ = op.read_sidecar(_USAGE)
            usage = {} if data is None else _usage(data)
            data, _ = op.read_sidecar(_STATE)
            stale = _state(data)["stale"]
            for name, life in lives.items():
                try:
                    with ExitStack() as stack:
                        skill = op.learned(stack, name)
                        if skill is None or op.owner(name) is not None:
                            continue
                        _, fields = _header(_read(skill, _MAIN).decode(), name)
                except (FileNotFoundError, ValueError, UnicodeError):
                    continue  # one damaged skill (missing or unparseable) is left out; the rest still list
                status = "stale" if stale.get(name) == life else "active"
                if fields["locked"] == "true":
                    status = "locked"
                elif fields["pinned"] == "true":
                    status = "pinned"
                used = usage.get(name, {})
                skills.append({"name": name, "description": fields["description"],
                               "uses": used.get("count", 0), "last_used": used.get("last_used"),
                               "status": status})
    except FileNotFoundError:
        return 200, {"skills": []}  # no skill store yet; viewing never creates it
    except (OSError, ValueError, OverflowError, RecursionError):
        return 503, {"error": "Skill store is unavailable."}
    return 200, {"skills": sorted(skills, key=lambda skill: (-skill["uses"], skill["name"]))}


def _skills_read(body, get_skills):
    from jarvis.tools.secrets import is_credential_name
    from .skill_store import StoreBusy, StoreError, _MAIN, _leaf

    name = _string_field(body, "name")
    if name is None:
        return 400, {"error": "Expected a skill name."}
    try:
        _leaf(name)
    except StoreError:
        return 400, {"error": "Invalid skill name."}
    missing = 404, {"error": "Skill not found."}
    if is_credential_name(name):
        return missing
    try:
        text = get_skills()._view(name, _MAIN, {}, readonly=True)
    except StoreBusy:
        return 503, {"error": "Skill store is busy."}
    except (StoreError, FileNotFoundError, UnicodeError):
        return missing
    except OSError:
        return 503, {"error": "Skill store is unavailable."}
    return 200, {"name": name, "text": text}


def _feed_answer(body, feed):
    """Answer an existing brief. The lookup may create the empty private feed folder."""
    if (not {"id", "action"} <= body.keys() <= {"id", "action", "text"}
            or not all(isinstance(value, str) for value in body.values())):
        return 400, {"error": "Expected a brief ID, an action and optional answer text."}
    bid, action = body["id"], body["action"]
    brief = feed.answer(bid, action, text=body.get("text"), return_brief=True)
    result = {"brief": brief}
    proposal_ref = brief["proposal_id"]
    if action == "approve" and proposal_ref is not None:
        result["executed"] = False
        if feed._execute is not None and _PROPOSAL_REF.fullmatch(proposal_ref):
            result["queued"] = True
    return 200, result


def _feed_feedback(body, feed):
    if body.keys() != {"id", "tag"} or not all(isinstance(value, str) for value in body.values()):
        return 400, {"error": "Expected a brief ID and a feedback tag."}
    return 200, {"brief": feed.feedback(body["id"], body["tag"], return_brief=True)}


def _chat_snapshot(body, chat):
    return 200, chat.snapshot()


def _chat_send(body, chat):
    if body.keys() != {"text"}:
        return 400, {"error": "Expected a chat message."}
    try:
        return 202, chat.send(body["text"])
    except ValueError:
        return 400, {"error": "Invalid chat message."}


def _chat_events(body, chat):
    if body.keys() != {"after"} or type(body["after"]) is not int or body["after"] < 0:
        return 400, {"error": "Expected a nonnegative event sequence number."}
    return 200, chat.events(body["after"])


def _chat_stop(body, chat):
    if body:
        return 400, {"error": "Expected an empty object."}
    return 200, chat.stop()


def _chat_new(body, chat):
    if body:
        return 400, {"error": "Expected an empty object."}
    return 200, chat.new_session()


def _approvals_list(body, chat):
    return 200, {"approvals": []} if chat is None else chat.approval_snapshot()


def _approvals_answer(body, chat):
    if (body.keys() != {"id", "digest", "decision"}
            or not all(isinstance(value, str) for value in body.values())
            or body["decision"] not in ("approve", "deny")):
        return 400, {"error": "Expected an approval ID, digest and decision."}
    if chat is None or chat.approvals is None:
        return 404, {"error": "Approval not found."}
    try:
        state = chat.approvals.answer(body["id"], body["digest"], body["decision"])
    except KeyError:
        return 404, {"error": "Approval not found."}
    except ApprovalConflict:
        return 409, {"error": "Approval conflicts with the pending request."}
    return 200, {"id": body["id"], "state": state}


def _learned_target(store, rid, *, rollback, nonblocking=False):
    with store._operation(initialize=False, nonblocking_read=nonblocking) as op:
        rows = op.records()
        target = next((row for row in rows if row["id"] == rid), None)
        if target is None or op.status(target) != "applied":
            return target, False, False
        if rollback:
            for row in reversed(rows):
                if (row["skill"], row["path"]) != (target["skill"], target["path"]) or op.status(row) != "applied":
                    continue
                repeated = (row["id"] != rid and row["op"] == "rollback" and row["actor"] == "owner"
                            and (row["before"], row["after"]) == (target["after"], target["before"]))
                return target, True, repeated
        return target, True, False


def _learned(body, data_dir, *, action):
    rollback = action == "rollback"
    keys = {"id"} if rollback else {"id", "on"}
    if (body.keys() != keys or not isinstance(body["id"], str)
            or (not rollback and type(body["on"]) is not bool)):
        return 400, {"error": "Invalid learned skill action."}

    from .skill_store import SkillStore, StoreBusy, StoreError, _ID

    rid = body["id"]
    not_found = 404, {"error": "Skill ledger record not found."}
    refused = 409, {"error": "Skill operation refused."}
    busy = 503, {"error": "Skill store is busy."}
    if not _ID.fullmatch(rid):
        return not_found
    store = SkillStore(data_dir / "skills", ledger=data_dir / "skill-ledger",
                       lock_deadline=time.monotonic() + FEED_LOCK_TIMEOUT)
    try:
        target, applied, repeated = _learned_target(store, rid, rollback=rollback)
    except FileNotFoundError:
        return not_found
    except StoreBusy:
        return busy
    except (OSError, ValueError):
        return refused
    if target is None:
        return not_found
    if not applied:
        return refused
    if repeated:
        return 200, {"changed": False}
    try:
        if rollback:
            store.rollback(rid)
            return 200, {"changed": True}
        set_flag = store.pin if action == "pin" else store.lock
        result = set_flag(target["skill"], body["on"])
        return 200, {"changed": result != "Skill flag is already in the requested state."}
    except StoreBusy:
        return busy
    except StoreError:
        # Another owner action may have completed the rollback after lookup.
        # After a write-phase refusal, this check can only clarify the result.
        if rollback:
            try:
                if _learned_target(store, rid, rollback=True, nonblocking=True)[2]:
                    return 200, {"changed": False}
            except (OSError, ValueError):
                pass
        return refused
    except (OSError, ValueError):
        return refused


def _voice_helper(body, control):
    if not isinstance(body, dict) or set(body) != {"action"} or body["action"] not in ("start", "stop"):
        return 400, {"error": "Invalid action."}
    if control is None:
        return 503, {"message": "The voice link is unavailable."}
    return control(body["action"])


def _voice_panel(body, panel):
    if panel is None:
        return 503, {"message": "Voice is unavailable."}
    return panel(body)


def _bridge_start(body, start):
    if body != {}:
        return 400, {"error": "Invalid bridge request."}
    if start is None:
        return 503, {"message": "The desktop bridge is unavailable."}
    return start()


def _computer_control(body, computer):
    if not isinstance(body, dict) or set(body) != {"action"} or body["action"] not in ("start", "stop", "status"):
        return 400, {"error": "Invalid action."}
    if computer is None:
        return 503, {"message": "Desktop driving is unavailable."}
    action = body["action"]
    if action == "start":
        try:
            return 200, {"code": computer.start(), "message": "Desktop driving started."}
        except ComputerError as exc:
            return 409, {"message": str(exc)}
    if action == "stop":
        stopped = computer.stop("owner")
        message = "Desktop driving stopped." if stopped else "Desktop driving was already stopped."
        return 200, {"stopped": stopped, "message": message}
    return 200, computer.status()


_COMPUTER_OP_FIELDS = {
    "screenshot": (), "click": ("x", "y"), "scroll": ("x", "y", "amount"),
    "type": ("text", "enter"), "key": ("keys",),
    "windows": (), "front": ("n",),
}


def _computer_do(body, computer):
    op = body.get("op") if isinstance(body, dict) else None
    fields = _COMPUTER_OP_FIELDS.get(op) if isinstance(op, str) else None
    if fields is None or set(body) != {"op", "code", *fields} or not isinstance(body["code"], str):
        return 400, {"error": "Invalid desktop driving request."}
    if computer is None:
        return 503, {"message": "Desktop driving is unavailable."}
    try:
        result = getattr(computer, op)(body["code"], **{field: body[field] for field in fields})
    except ComputerError as exc:
        return 409, {"message": str(exc)}
    return 200, {"windows": result} if op == "windows" else result


ROUTES: dict[tuple[str, str], Route] = {
    ("GET", "/v3/owner/whoami"): Route(lambda body: (200, {"owner": True})),
    ("POST", "/v3/owner/ping"): Route(lambda body: (200, {"ok": True})),
    ("GET", "/v3/owner/voice"): Route(_voice_panel, with_voice_panel=True),
    ("POST", "/v3/owner/voice/settings"): Route(_voice_panel, with_voice_panel=True),
    ("POST", "/v3/owner/voice/helper"): Route(_voice_helper, with_voice_helper=True),
    ("POST", "/v3/owner/bridge/start"): Route(_bridge_start, with_bridge_start=True),
    ("POST", "/v3/owner/computer"): Route(_computer_control, with_computer=True),
    ("POST", "/v3/owner/computer/do"): Route(_computer_do, with_computer=True),
    ("GET", "/v3/owner/work"): Route(_work_snapshot, with_work=True),
    ("POST", "/v3/owner/work/show"): Route(_work_show, with_work_service=True),
    ("POST", "/v3/owner/work/close"): Route(_work_close, with_work=True),
    ("POST", "/v3/owner/work/send"): Route(_work_send, with_work_service=True, with_error_detail=True),
    ("GET", "/v3/owner/vault"): Route(_vault_list, with_vault=True),
    ("POST", "/v3/owner/vault/read"): Route(_vault_read, with_vault=True),
    ("POST", "/v3/owner/vault/edit"): Route(partial(_vault_write, archive=False), with_vault=True, with_error_detail=True),
    ("POST", "/v3/owner/vault/archive"): Route(partial(_vault_write, archive=True), with_vault=True, with_error_detail=True),
    ("GET", "/v3/owner/skills"): Route(_skills_list, with_skills=True),
    ("POST", "/v3/owner/skills/read"): Route(_skills_read, with_skills=True),
    ("GET", "/v3/owner/feed"): Route(_feed_snapshot, with_feed=True),
    ("POST", "/v3/owner/feed/answer"): Route(_feed_answer, with_feed=True),
    ("POST", "/v3/owner/feed/feedback"): Route(_feed_feedback, with_feed=True),
    ("POST", "/v3/owner/proposal"): Route(_proposal_details, with_feed=True, with_proposals=True),
    ("GET", "/v3/owner/chat"): Route(_chat_snapshot, with_chat=True),
    ("POST", "/v3/owner/chat/send"): Route(_chat_send, with_chat=True),
    ("POST", "/v3/owner/chat/stop"): Route(_chat_stop, with_chat=True),
    ("POST", "/v3/owner/chat/events"): Route(_chat_events, with_chat=True),
    ("POST", "/v3/owner/chat/new"): Route(_chat_new, with_chat=True),
    ("GET", "/v3/owner/approvals"): Route(_approvals_list, with_chat=True),
    ("POST", "/v3/owner/approvals/answer"): Route(_approvals_answer, with_chat=True),
    ("POST", "/v3/owner/learned/rollback"): Route(partial(_learned, action="rollback"), with_data_dir=True),
    ("POST", "/v3/owner/learned/pin"): Route(partial(_learned, action="pin"), with_data_dir=True),
    ("POST", "/v3/owner/learned/lock"): Route(partial(_learned, action="lock"), with_data_dir=True),
}
PUBLIC = frozenset(key for key, route in ROUTES.items() if not route.owner)


def is_owner(handler: BaseHTTPRequestHandler) -> bool:
    """Recognize the HUD page on the v3 loopback listener.

    The strict Host check refuses rebound names. Same-origin GET and HEAD
    often omit Origin, so a plain read can use browser fetch metadata instead.
    Page scripts cannot set that header. Programs on the owner's machine can
    supply these headers themselves.
    """
    if getattr(handler.server, "remote_only", False):
        return False
    port = handler.server.server_port
    if handler.server.server_address != ("127.0.0.1", port):
        return False
    # The email parser also records MIME body defects based on Content-Type.
    # Only consider defects that can hide or misinterpret HTTP headers here.
    if any(isinstance(defect, _MALFORMED_HEADERS) for defect in handler.headers.defects):
        return False
    if handler.folded_headers & {b"host", b"origin", b"sec-fetch-site"}:
        return False
    hosts = handler.headers.get_all("Host", [])
    if len(hosts) != 1 or not config.own_host_header(hosts[0], port):
        return False

    read = handler.command in ("GET", "HEAD")
    sites = handler.headers.get_all("Sec-Fetch-Site", [])
    if len(sites) > 1 or sites == ["cross-site"]:
        return False
    origins = handler.headers.get_all("Origin", [])
    if origins:
        return origins == [f"http://{hosts[0]}"] and (read or sites in ([], ["same-origin"]))
    return read and sites == ["same-origin"] and "Upgrade" not in handler.headers
