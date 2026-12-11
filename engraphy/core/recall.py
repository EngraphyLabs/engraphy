"""Read-path recall stats. Normative: design/02 (§Search "Recall stats batched
on every read"; §Non-goals "recall_count/last_recalled_at are collected from day
one"). QUESTIONS.md "recall-stats-vs-nodes-touch" resolved 2026-07-16 (Devon,
option a): the nodes_touch trigger (migration 0012) leaves updated_at untouched
for a recall-only update, so a read can bump recall stats without pretending the
node was edited.

One helper, called by every read path (search now; get / traverse / briefing as
they land) so the semantics live in one place: +1 recall_count, last_recalled_at
= now(), for exactly the nodes the read SURFACED, in ONE batched statement.
"""


async def bump_recall(cur, node_ids) -> None:
    """Batched recall bump for the nodes a read returned. Runs inside the read's
    own transaction (the trigger keeps updated_at stable). The ids are the
    SURFACED results -- nodes the caller actually saw -- not every scanned
    candidate. Empty -> no-op.

    Goes through engraphy_bump_recall (migration 0029), not a plain UPDATE: the
    nodes UPDATE policy is USING readable / WITH CHECK writable, so a plain
    UPDATE over a node in a team-read scope, or one held by a read-level grant,
    failed the whole read. The function re-imposes space and READABLE scope
    explicitly and touches only the two recall columns, so a read needs read
    rights and nothing more."""
    ids = list(node_ids)
    if not ids:
        return
    await cur.execute("SELECT engraphy_bump_recall(%s::uuid[])", (ids,))
