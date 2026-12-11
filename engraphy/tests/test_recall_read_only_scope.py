"""A read that surfaces a node the caller can READ but not WRITE must succeed
and bump that node's recall stats (migration 0029).

Before 0029, bump_recall was a plain UPDATE under the nodes_update policy
(USING readable / WITH CHECK writable), so a member's traverse/search/briefing
that surfaced a node from another member's `team-read` scope, or from a scope
held by a `read`-level grant, failed with an RLS violation and rolled back.
Runs through the real app-role pool so RLS is live.
"""
import pytest
from psycopg.types.json import Jsonb

from engraphy.core.recall import bump_recall
from engraphy.core.traverse import traverse
from engraphy.server.db import transaction

SPACE = "recall-ro"
_UNIT_VEC = "[" + ",".join(["1.0"] + ["0.0"] * 383) + "]"
TEAM_NODE = "00000000-0000-4000-8000-0000000000a1"
GRANT_NODE = "00000000-0000-4000-8000-0000000000a2"
PRIVATE_NODE = "00000000-0000-4000-8000-0000000000a3"


def _cleanup(conn):
    cur = conn.cursor()
    for t in ("edges", "nodes", "node_types", "scope_grants", "scopes", "principals"):
        cur.execute(f"DELETE FROM {t} WHERE space_id = %s", (SPACE,))
    cur.execute("DELETE FROM spaces WHERE id = %s", (SPACE,))
    conn.commit()


@pytest.fixture
def seeded(conn):
    _cleanup(conn)
    cur = conn.cursor()
    cur.execute("INSERT INTO spaces (id, display_name) VALUES (%s, 'Recall RO')", (SPACE,))
    cur.execute("INSERT INTO principals (space_id, id, display_name) VALUES "
                "(%s, 'owner', 'Owner'), (%s, 'reader', 'Reader')", (SPACE, SPACE))
    cur.execute(
        "INSERT INTO scopes (space_id, id, display_name, owner_principal, visibility, ambient) VALUES "
        "(%s, 'org', 'Org', 'owner', 'team-read', true), "
        "(%s, 'shared', 'Shared', 'owner', 'private', false), "
        "(%s, 'secret', 'Secret', 'owner', 'private', false)",
        (SPACE, SPACE, SPACE),
    )
    cur.execute("INSERT INTO scope_grants (space_id, scope_id, principal, level) "
                "VALUES (%s, 'shared', 'reader', 'read')", (SPACE,))
    cur.execute("INSERT INTO node_types (space_id, name, description, attr_spec) "
                "VALUES (%s, 'note', 'loose', %s)", (SPACE, Jsonb({"attrs": {"closed": False}})))
    for nid, scope in ((TEAM_NODE, "org"), (GRANT_NODE, "shared"), (PRIVATE_NODE, "secret")):
        cur.execute(
            "INSERT INTO nodes (id, space_id, type, scope_id, title, body, attrs, embedding, "
            "embedding_model, source_client, author_principal) "
            "VALUES (%s, %s, 'note', %s, %s, 'body', %s, %s::vector, 'test-model', 'pytest', 'owner')",
            (nid, SPACE, scope, f"Node in {scope}", Jsonb({}), _UNIT_VEC),
        )
    conn.commit()
    yield
    _cleanup(conn)


def _recall(conn, nid):
    cur = conn.cursor()
    cur.execute("SELECT recall_count, updated_at FROM nodes WHERE id = %s", (nid,))
    row = cur.fetchone()
    conn.commit()
    return row


async def test_traverse_over_a_team_read_node_succeeds_and_bumps_recall(pool, conn, seeded):
    before, updated_before = _recall(conn, TEAM_NODE)
    result = await traverse(pool, SPACE, "reader", TEAM_NODE, "out")
    assert [n["id"] for n in result["nodes"]] == [TEAM_NODE]
    after, updated_after = _recall(conn, TEAM_NODE)
    assert after == before + 1
    assert updated_after == updated_before  # a read is not an edit


async def test_bump_over_a_read_grant_node_succeeds(pool, conn, seeded):
    before, _ = _recall(conn, GRANT_NODE)
    async with transaction(pool, SPACE, "reader") as c:
        await bump_recall(c.cursor(), [GRANT_NODE])
    assert _recall(conn, GRANT_NODE)[0] == before + 1


async def test_bump_never_touches_a_node_the_caller_cannot_read(pool, conn, seeded):
    before, _ = _recall(conn, PRIVATE_NODE)
    async with transaction(pool, SPACE, "reader") as c:
        await bump_recall(c.cursor(), [PRIVATE_NODE, TEAM_NODE])
    assert _recall(conn, PRIVATE_NODE)[0] == before


async def test_bump_never_crosses_spaces(pool, conn, seeded):
    before, _ = _recall(conn, TEAM_NODE)
    async with transaction(pool, "some-other-space", "reader") as c:
        await bump_recall(c.cursor(), [TEAM_NODE])
    assert _recall(conn, TEAM_NODE)[0] == before


async def test_the_function_edits_nothing_but_recall_columns(pool, conn, seeded):
    """The definer function is the one write path that skips WITH CHECK, so
    pin that it cannot carry a content edit: its only argument is ids."""
    cur = conn.cursor()
    cur.execute("SELECT pg_get_function_arguments('engraphy_bump_recall(uuid[])'::regprocedure)")
    assert cur.fetchone()[0] == "node_ids uuid[]"
    conn.commit()
