-- Run against the dedicated new database after ingesting a real MLB game.
-- No data modifications.
SELECT DB_NAME() AS database_name;
SELECT * FROM mlb_admin.Migration ORDER BY filename;

DECLARE @game_pk int = 631377;
SELECT *
FROM baseball.GameValidation
WHERE game_pk = @game_pk;

SELECT load_id, disposition, payload_sha256, observed_at_utc,
       loaded_at_utc, play_count, pitch_count
FROM raw.GameLoad
WHERE game_pk = @game_pk
ORDER BY load_id;

SELECT game_pk, payload_sha256, size_bytes, relative_path,
       first_observed_at_utc, source
FROM raw.GameFeed
WHERE game_pk = @game_pk;

SELECT TOP (20) p.at_bat_index, p.event_index, p.pitch_number,
       pa.inning, pa.half_inning, pa.pitcher_id, pa.batter_id,
       p.pitch_type, p.start_speed, p.spin_rate, p.plate_x, p.plate_z,
       p.balls_after, p.strikes_after
FROM baseball.Pitch p
JOIN baseball.Play pa
  ON p.game_pk = pa.game_pk AND p.at_bat_index = pa.at_bat_index
WHERE p.game_pk = @game_pk
ORDER BY p.at_bat_index, p.event_index;

-- Expect 0 rows for any of these. Keys are enforced by PK/FK constraints;
-- this confirms the visible loaded hierarchy.
SELECT game_pk, at_bat_index, COUNT_BIG(*) AS occurrences
FROM baseball.Play GROUP BY game_pk, at_bat_index HAVING COUNT_BIG(*) > 1;
SELECT game_pk, at_bat_index, event_index, COUNT_BIG(*) AS occurrences
FROM baseball.Pitch GROUP BY game_pk, at_bat_index, event_index HAVING COUNT_BIG(*) > 1;
