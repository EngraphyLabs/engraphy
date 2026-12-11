-- migrate:up
-- Recall stats for a node the caller can READ but not WRITE.
--
-- bump_recall (engraphy/core/recall.py) ran a plain `UPDATE nodes SET
-- recall_count = ...` inside every read (search, traverse, briefing). The
-- nodes_update policy is USING readable / WITH CHECK writable, so as soon as a
-- read surfaced a node in a scope the caller can read but not write -- a
-- `team-read` scope, or a `read`-level grant -- Postgres refused the new row
-- and the whole read rolled back. A team-read ambient scope joins every
-- member's scope set, so one such scope broke search and briefing for everyone
-- but its owner, and a member who owned one could break teammates' reads on
-- purpose by filling it with broadly matching nodes.
--
-- The bump is not an edit (migration 0012 already keeps updated_at still for
-- it), so it should not need write rights. It now goes through this function,
-- which runs as its owner and re-imposes, explicitly, the only conditions a
-- recall bump needs: the node is in the caller's space and in a scope the
-- caller can READ. It touches recall_count and last_recalled_at and nothing
-- else, so it cannot be used to edit content.
--
-- The owner must bypass row security (the superuser that applies migrations,
-- as every shipped install does), because nodes has FORCE ROW LEVEL SECURITY:
-- an owner subject to it would hit the same WITH CHECK this replaces.
CREATE FUNCTION engraphy_bump_recall(node_ids uuid[]) RETURNS void
    LANGUAGE sql VOLATILE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  UPDATE nodes
     SET recall_count = recall_count + 1, last_recalled_at = now()
   WHERE id = ANY(node_ids)
     AND space_id = current_setting('engraphy.space_id', true)
     AND scope_id IN (SELECT engraphy_readable_scopes())
$$;

REVOKE ALL ON FUNCTION engraphy_bump_recall(uuid[]) FROM PUBLIC;

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'engraphy_app') THEN
    GRANT EXECUTE ON FUNCTION engraphy_bump_recall(uuid[]) TO engraphy_app;
  END IF;
END $$;

-- migrate:down
DROP FUNCTION engraphy_bump_recall(uuid[]);
