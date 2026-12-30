-- Applied by mlb-engine init-db. Each GO-delimited batch is executed in one transaction.
-- New schemas only; no destructive operations on the legacy data warehouse.
IF SCHEMA_ID(N'raw') IS NULL EXEC(N'CREATE SCHEMA [raw]');
IF SCHEMA_ID(N'baseball') IS NULL EXEC(N'CREATE SCHEMA [baseball]');
GO
CREATE TABLE [raw].[GameFeed] (
    [game_pk] int NOT NULL,
    [payload_sha256] char(64) NOT NULL,
    [relative_path] nvarchar(512) NOT NULL,
    [size_bytes] bigint NOT NULL,
    [first_observed_at_utc] datetime2(6) NOT NULL,
    [source] nvarchar(32) NOT NULL,
    CONSTRAINT [PK_GameFeed] PRIMARY KEY ([game_pk], [payload_sha256]),
    CONSTRAINT [CK_GameFeed_size] CHECK ([size_bytes] > 0)
);
GO
CREATE TABLE [baseball].[Game] (
    [game_pk] int NOT NULL CONSTRAINT [PK_Game] PRIMARY KEY,
    [season] smallint NOT NULL,
    [game_type] varchar(2) NOT NULL,
    [official_date] date NOT NULL,
    [scheduled_start_utc] datetime2(6) NOT NULL,
    [status] nvarchar(64) NOT NULL,
    [home_team_id] int NOT NULL,
    [away_team_id] int NOT NULL,
    [venue_id] int NULL,
    [home_runs] int NOT NULL,
    [away_runs] int NOT NULL,
    [payload_sha256] char(64) NOT NULL,
    [observed_at_utc] datetime2(6) NOT NULL,
    [loaded_at_utc] datetime2(6) NOT NULL CONSTRAINT [DF_Game_loaded] DEFAULT SYSUTCDATETIME(),
    CONSTRAINT [CK_Game_teams] CHECK ([home_team_id] <> [away_team_id]),
    CONSTRAINT [CK_Game_score] CHECK ([home_runs] >= 0 AND [away_runs] >= 0),
    CONSTRAINT [FK_Game_Feed] FOREIGN KEY ([game_pk], [payload_sha256])
        REFERENCES [raw].[GameFeed] ([game_pk], [payload_sha256])
);
CREATE INDEX [IX_Game_season_date] ON [baseball].[Game] ([season], [official_date], [game_type]);
GO
-- Grain: one entry of liveData.plays.allPlays (including non-PA events).
-- at_bat_index is a source index, not an official at-bat/plate-appearance count.
CREATE TABLE [baseball].[Play] (
    [game_pk] int NOT NULL,
    [at_bat_index] int NOT NULL,
    [inning] smallint NOT NULL,
    [half_inning] nvarchar(16) NULL,
    [pitcher_id] int NULL,
    [batter_id] int NULL,
    [pitch_hand] nvarchar(8) NULL,
    [bat_side] nvarchar(8) NULL,
    [start_utc] datetime2(6) NULL,
    [end_utc] datetime2(6) NULL,
    [is_complete] bit NULL,
    [is_scoring_play] bit NULL,
    [result_type] nvarchar(32) NULL,
    [event_type] nvarchar(128) NULL,
    [event_name] nvarchar(128) NULL,
    [rbi] smallint NULL,
    [home_score] int NULL,
    [away_score] int NULL,
    CONSTRAINT [PK_Play] PRIMARY KEY ([game_pk], [at_bat_index]),
    CONSTRAINT [FK_Play_Game] FOREIGN KEY ([game_pk]) REFERENCES [baseball].[Game] ([game_pk]),
    CONSTRAINT [CK_Play_indices] CHECK ([at_bat_index] >= 0 AND [inning] > 0)
);
CREATE INDEX [IX_Play_pitcher] ON [baseball].[Play] ([pitcher_id], [game_pk]);
CREATE INDEX [IX_Play_batter] ON [baseball].[Play] ([batter_id], [game_pk]);
GO
-- Grain: one source pitch event within a play. Counts are POST pitch.
-- x0/y0/z0 are source coordinate values, not necessarily true measured release position.
CREATE TABLE [baseball].[Pitch] (
    [game_pk] int NOT NULL,
    [at_bat_index] int NOT NULL,
    [event_index] int NOT NULL,
    [source_play_id] nvarchar(128) NULL,
    [pitch_number] smallint NULL,
    [start_utc] datetime2(6) NULL,
    [end_utc] datetime2(6) NULL,
    [pitch_type] nvarchar(16) NULL,
    [call_code] nvarchar(16) NULL,
    [is_ball] bit NULL,
    [is_strike] bit NULL,
    [is_in_play] bit NULL,
    [balls_after] smallint NULL,
    [strikes_after] smallint NULL,
    [outs_after] smallint NULL,
    [zone] smallint NULL,
    [start_speed] float NULL,
    [end_speed] float NULL,
    [strike_zone_top] float NULL,
    [strike_zone_bottom] float NULL,
    [plate_x] float NULL,
    [plate_z] float NULL,
    [pfx_x] float NULL,
    [pfx_z] float NULL,
    [x0] float NULL,
    [y0] float NULL,
    [z0] float NULL,
    [vx0] float NULL,
    [vy0] float NULL,
    [vz0] float NULL,
    [ax] float NULL,
    [ay] float NULL,
    [az] float NULL,
    [spin_rate] float NULL,
    [spin_direction] float NULL,
    [break_angle] float NULL,
    [break_length] float NULL,
    [launch_speed] float NULL,
    [launch_angle] float NULL,
    [hit_distance] float NULL,
    [trajectory] nvarchar(64) NULL,
    CONSTRAINT [PK_Pitch] PRIMARY KEY ([game_pk], [at_bat_index], [event_index]),
    CONSTRAINT [FK_Pitch_Play] FOREIGN KEY ([game_pk], [at_bat_index])
        REFERENCES [baseball].[Play] ([game_pk], [at_bat_index]),
    CONSTRAINT [CK_Pitch_index] CHECK ([event_index] >= 0)
);
GO
-- Successful processing attempts. Failed validation is reported by CLI; the raw
-- observation manifest survives failures outside the database transaction.
CREATE TABLE [raw].[GameLoad] (
    [load_id] bigint IDENTITY(1,1) NOT NULL PRIMARY KEY,
    [game_pk] int NOT NULL,
    [payload_sha256] char(64) NOT NULL,
    [observed_at_utc] datetime2(6) NOT NULL,
    [loaded_at_utc] datetime2(6) NOT NULL DEFAULT SYSUTCDATETIME(),
    [disposition] varchar(16) NOT NULL,
    [play_count] int NOT NULL,
    [pitch_count] int NOT NULL,
    CONSTRAINT [FK_GameLoad_Feed] FOREIGN KEY ([game_pk], [payload_sha256])
        REFERENCES [raw].[GameFeed] ([game_pk], [payload_sha256]),
    CONSTRAINT [CK_GameLoad_disposition] CHECK ([disposition] IN ('inserted','replaced','unchanged'))
);
GO
CREATE VIEW [baseball].[GameValidation] AS
SELECT g.game_pk, g.season, g.game_type, g.official_date,
       g.home_team_id, g.away_team_id, g.home_runs, g.away_runs,
       g.payload_sha256, g.observed_at_utc,
       p.play_count, t.pitch_count,
       CAST(CASE WHEN g.home_runs > g.away_runs THEN 1
                 WHEN g.home_runs < g.away_runs THEN 0 ELSE NULL END AS bit) AS home_win
FROM [baseball].[Game] g
CROSS APPLY (
    SELECT COUNT_BIG(*) AS play_count FROM [baseball].[Play] p WHERE p.game_pk = g.game_pk
) p
CROSS APPLY (
    SELECT COUNT_BIG(*) AS pitch_count FROM [baseball].[Pitch] t WHERE t.game_pk = g.game_pk
) t;
