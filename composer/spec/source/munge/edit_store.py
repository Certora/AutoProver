from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
from typing import cast
from langgraph.store.base import BaseStore
from pydantic import BaseModel


@dataclass(frozen=True)
class MungeEditor:
    """The munge editor sub-agent, commissioned through the author's
    edit-request tool. Every record written before attribution existed has
    this provenance — it was the only committer."""


@dataclass(frozen=True)
class PluginEditor:
    """A pipeline plugin proposed this edit through the edit store staged into
    its contributed tools; the CVL author still decides whether to apply it."""
    plugin: str


type EditAttribution = MungeEditor | PluginEditor


def _attribution_payload(a: EditAttribution) -> dict:
    match a:
        case MungeEditor():
            return {"kind": "munge-editor"}
        case PluginEditor(plugin=plugin):
            return {"kind": "plugin", "plugin": plugin}


def _attribution_of(v: object) -> EditAttribution:
    match v:
        case None:
            return MungeEditor()
        case {"kind": "munge-editor"}:
            return MungeEditor()
        case {"kind": "plugin", "plugin": str(plugin)}:
            return PluginEditor(plugin=plugin)
        case _:
            raise ValueError(f"Unrecognized edit attribution payload: {v!r}")


def vfs_digest(vfs: dict[str, str]) -> str:
    """An overlay's identity: an edit's id in the store, and what a review approves. Each path is
    hashed with its text, length-prefixed so that no two different overlays encode alike."""
    hasher = hashlib.sha256()
    for nm in sorted(vfs.keys()):
        for part in (nm, vfs[nm]):
            encoded = part.encode("utf-8")
            hasher.update(len(encoded).to_bytes(8, "big"))
            hasher.update(encoded)
    return hasher.hexdigest()


@dataclass(frozen=True)
class StoredEdit:
    """A committed edit: the full VFS snapshot, the committer's account of it,
    and who committed it. The description fields ride into the edit-history log
    and the final deliverable, so a reader can tell why the source was changed
    without reconstructing the diff; ``attribution`` says on whose authority."""
    vfs: dict[str, str]
    executive_summary: str
    why_sound: str
    attribution: EditAttribution
    #: A digest of each file in ``vfs`` as it was before any edit, ``None`` for one that did not
    #: exist. A file is missing here when its committer recorded nothing for it.
    edited_from: dict[str, str | None] = field(default_factory=dict)


@dataclass
class EditStore:
    _store: BaseStore
    _target_ns: tuple[str, ...]

    async def read(self, id: str) -> StoredEdit | None:
        res = await self._store.aget(self._target_ns, id)
        if res is None:
            return None
        v = res.value
        return StoredEdit(
            vfs=cast(dict[str, str], v["vfs"]),
            executive_summary=cast(str, v["executive_summary"]),
            why_sound=cast(str, v["why_sound"]),
            attribution=_attribution_of(v.get("attribution")),
            edited_from=cast(dict[str, str | None], v.get("edited_from", {})),
        )

    async def commit(
        self, vfs: dict[str, str], *, executive_summary: str, why_sound: str,
        attribution: EditAttribution, edited_from: Mapping[str, str | None] | None = None,
    ) -> str:
        id = vfs_digest(vfs)
        await self._store.aput(self._target_ns, id, {
            "vfs": {**vfs},
            "executive_summary": executive_summary,
            "why_sound": why_sound,
            "attribution": _attribution_payload(attribution),
            "edited_from": dict(edited_from or {}),
        })
        return id


class AppliedEdit(BaseModel):
    """Provenance of one applied source edit: its edit-store id and the
    editor's account of what changed and why it is acceptable."""
    edit_id: str
    executive_summary: str
    why_sound: str


async def applied_edits(store: EditStore, history: Sequence[str]) -> list[AppliedEdit]:
    """The editor's account of each edit in an author's ``version_history``, in order.

    Raises :class:`LookupError` for an id the store does not hold: a history is only ever written
    from ids the store handed out, so a missing one means the store and the checkpoint disagree."""
    accounts: list[AppliedEdit] = []
    for edit_id in history:
        rec = await store.read(edit_id)
        if rec is None:
            raise LookupError(f"edit {edit_id} in history but absent from the edit store")
        accounts.append(AppliedEdit(
            edit_id=edit_id,
            executive_summary=rec.executive_summary,
            why_sound=rec.why_sound,
        ))
    return accounts
