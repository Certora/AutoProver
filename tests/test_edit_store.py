"""An edit's id in the run's store is the identity of its overlay."""

import pytest
from langgraph.store.memory import InMemoryStore

from composer.spec.source.munge.edit_store import EditStore, MungeEditor


async def _commit(store: EditStore, vfs: dict[str, str]) -> str:
    return await store.commit(vfs, executive_summary="s", why_sound="w", attribution=MungeEditor())


@pytest.mark.asyncio
async def test_the_same_text_at_two_paths_is_two_edits():
    """Two editors can write identical text to different files. Each edit keeps its own snapshot:
    one must not overwrite the other's, or committing the first applies the second's tree."""
    store = EditStore(InMemoryStore(), ("edits",))
    first = await _commit(store, {"src/A.sol": "contract X {}\n"})
    second = await _commit(store, {"src/B.sol": "contract X {}\n"})
    assert first != second
    stored = await store.read(first)
    assert stored is not None and stored.vfs == {"src/A.sol": "contract X {}\n"}


@pytest.mark.asyncio
async def test_a_file_boundary_is_part_of_the_id():
    store = EditStore(InMemoryStore(), ("edits",))
    one = await _commit(store, {"a": "x\0y"})
    two = await _commit(store, {"a": "x", "b": "y"})
    assert one != two


@pytest.mark.asyncio
async def test_an_overlay_has_one_id():
    store = EditStore(InMemoryStore(), ("edits",))
    vfs = {"src/A.sol": "a\n", "src/B.sol": "b\n"}
    assert await _commit(store, vfs) == await _commit(store, dict(reversed(vfs.items())))
