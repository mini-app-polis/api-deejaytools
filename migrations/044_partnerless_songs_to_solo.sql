-- Migration 044: every song is for a partner or a managed partnership
--
-- A song is for a partner (a real one, or a solo, team or other
-- placeholder) or a managed partnership. Songs with neither (soft-deleted
-- ones too) take their owner's Solo placeholder (kind 'solo') as their
-- partner; an owner without one gets one, named as the owner is. An owner
-- with several uses their oldest.
--
-- Only the rows move: the songs' Drive files keep their names and tags
-- until the song is next edited.
--
-- Idempotent: placeholders are created only for owners who still have a
-- song with neither and no Solo placeholder, and only songs with neither
-- are updated, so a second run finds nothing to do.

INSERT INTO partners (id, user_id, first_name, last_name, email,
                      linked_user_id, created_at, updated_at,
                      partner_role, kind)
SELECT gen_random_uuid()::text,
       u.id,
       CASE
         WHEN btrim(coalesce(u.first_name, '') || coalesce(u.last_name, '')) = ''
           THEN coalesce(btrim(u.display_name), '')
         ELSE coalesce(btrim(u.first_name), '')
       END,
       CASE
         WHEN btrim(coalesce(u.first_name, '') || coalesce(u.last_name, '')) = ''
           THEN ''
         ELSE coalesce(btrim(u.last_name), '')
       END,
       NULL,
       NULL,
       (extract(epoch FROM clock_timestamp()) * 1000)::bigint,
       (extract(epoch FROM clock_timestamp()) * 1000)::bigint,
       'follower',
       'solo'
  FROM users u
 WHERE EXISTS (
         SELECT 1 FROM songs s
          WHERE s.user_id = u.id
            AND s.partner_id IS NULL
            AND s.managed_partnership_id IS NULL
       )
   AND NOT EXISTS (
         SELECT 1 FROM partners p WHERE p.user_id = u.id AND p.kind = 'solo'
       );

UPDATE songs s
   SET partner_id = solo.id
  FROM (
    SELECT DISTINCT ON (p.user_id) p.user_id, p.id
      FROM partners p
     WHERE p.kind = 'solo'
     ORDER BY p.user_id, p.created_at, p.id
  ) solo
 WHERE s.user_id = solo.user_id
   AND s.partner_id IS NULL
   AND s.managed_partnership_id IS NULL;
