-- Materialize official boxscore facts by game-feed revision. Older revisions survive
-- corrections but only the current canonical game hash is exposed through current views.
CREATE TABLE [baseball].[GameBoxscoreRevision] (
    [game_pk] int NOT NULL,
    [payload_sha256] char(64) NOT NULL,
    [materialized_at_utc] datetime2(6) NOT NULL DEFAULT SYSUTCDATETIME(),
    [team_count] int NOT NULL CHECK ([team_count]=2),
    [player_count] int NOT NULL CHECK ([player_count]>0),
    [venue_count] int NOT NULL CHECK ([venue_count] IN (0,1)),
    [batter_count] int NOT NULL CHECK ([batter_count]>0),
    [pitcher_count] int NOT NULL CHECK ([pitcher_count]>0),
    CONSTRAINT [PK_GameBoxscoreRevision] PRIMARY KEY ([game_pk],[payload_sha256]),
    CONSTRAINT [FK_Boxscore_Game] FOREIGN KEY ([game_pk]) REFERENCES [baseball].[Game] ([game_pk]),
    CONSTRAINT [FK_Boxscore_Feed] FOREIGN KEY ([game_pk],[payload_sha256])
        REFERENCES [raw].[GameFeed] ([game_pk],[payload_sha256])
);
GO
CREATE TABLE [baseball].[TeamGameSnapshot] (
    [game_pk] int NOT NULL,
    [payload_sha256] char(64) NOT NULL,
    [team_id] int NOT NULL,
    [team_name] nvarchar(128) NULL,
    [abbreviation] nvarchar(16) NULL,
    [league_id] int NULL,
    [division_id] int NULL,
    CONSTRAINT [PK_TeamGameSnapshot] PRIMARY KEY ([game_pk],[payload_sha256],[team_id]),
    CONSTRAINT [FK_TeamGameSnapshot_Revision] FOREIGN KEY ([game_pk],[payload_sha256]) REFERENCES [baseball].[GameBoxscoreRevision] ([game_pk],[payload_sha256])
);
GO
CREATE TABLE [baseball].[VenueGameSnapshot] (
    [game_pk] int NOT NULL,
    [payload_sha256] char(64) NOT NULL,
    [venue_id] int NOT NULL,
    [venue_name] nvarchar(200) NULL,
    [city] nvarchar(100) NULL,
    [state] nvarchar(100) NULL,
    [country] nvarchar(100) NULL,
    CONSTRAINT [PK_VenueGameSnapshot] PRIMARY KEY ([game_pk],[payload_sha256],[venue_id]),
    CONSTRAINT [FK_VenueGameSnapshot_Revision] FOREIGN KEY ([game_pk],[payload_sha256]) REFERENCES [baseball].[GameBoxscoreRevision] ([game_pk],[payload_sha256])
);
GO
CREATE TABLE [baseball].[PlayerGameSnapshot] (
    [game_pk] int NOT NULL,
    [payload_sha256] char(64) NOT NULL,
    [team_id] int NOT NULL,
    [player_id] int NOT NULL,
    [full_name] nvarchar(200) NULL,
    [position_code] nvarchar(16) NULL,
    [primary_position_code] nvarchar(16) NULL,
    [bat_side] nvarchar(8) NULL,
    [pitch_hand] nvarchar(8) NULL,
    [batting_order] int NULL,
    [pitcher_sequence] smallint NULL,
    CONSTRAINT [PK_PlayerGameSnapshot] PRIMARY KEY ([game_pk],[payload_sha256],[team_id],[player_id]),
    CONSTRAINT [FK_PlayerGameSnapshot_Revision] FOREIGN KEY ([game_pk],[payload_sha256]) REFERENCES [baseball].[GameBoxscoreRevision] ([game_pk],[payload_sha256]),
    CONSTRAINT [FK_PlayerGameSnapshot_Team] FOREIGN KEY ([game_pk],[payload_sha256],[team_id]) REFERENCES [baseball].[TeamGameSnapshot] ([game_pk],[payload_sha256],[team_id])
);
GO
CREATE TABLE [baseball].[TeamBoxscore] (
    [game_pk] int NOT NULL,
    [payload_sha256] char(64) NOT NULL,
    [team_id] int NOT NULL,
    [side] varchar(4) NOT NULL CHECK ([side] IN ('home','away')),
    [bat_plate_appearances] int NULL,
    [bat_at_bats] int NULL,
    [bat_runs] int NULL,
    [bat_hits] int NULL,
    [bat_doubles] int NULL,
    [bat_triples] int NULL,
    [bat_home_runs] int NULL,
    [bat_rbi] int NULL,
    [bat_walks] int NULL,
    [bat_intentional_walks] int NULL,
    [bat_strikeouts] int NULL,
    [bat_hit_by_pitch] int NULL,
    [bat_sac_flies] int NULL,
    [bat_sac_bunts] int NULL,
    [bat_stolen_bases] int NULL,
    [bat_caught_stealing] int NULL,
    [bat_ground_into_double_play] int NULL,
    [bat_left_on_base] int NULL,
    [pitch_games_started] int NULL,
    [pitch_batters_faced] int NULL,
    [pitch_runs] int NULL,
    [pitch_earned_runs] int NULL,
    [pitch_hits] int NULL,
    [pitch_home_runs] int NULL,
    [pitch_walks] int NULL,
    [pitch_intentional_walks] int NULL,
    [pitch_strikeouts] int NULL,
    [pitch_hit_batsmen] int NULL,
    [pitch_number_of_pitches] int NULL,
    [pitch_pitches_thrown] int NULL,
    [pitch_balls] int NULL,
    [pitch_strikes] int NULL,
    [pitch_wild_pitches] int NULL,
    [pitch_balks] int NULL,
    [pitch_outs_recorded] int NULL,
    CONSTRAINT [PK_TeamBoxscore] PRIMARY KEY ([game_pk],[payload_sha256],[team_id]),
    CONSTRAINT [FK_TeamBoxscore_Revision] FOREIGN KEY ([game_pk],[payload_sha256]) REFERENCES [baseball].[GameBoxscoreRevision] ([game_pk],[payload_sha256]),
    CONSTRAINT [FK_TeamBoxscore_Team] FOREIGN KEY ([game_pk],[payload_sha256],[team_id]) REFERENCES [baseball].[TeamGameSnapshot] ([game_pk],[payload_sha256],[team_id]),
    CONSTRAINT [UQ_TeamBoxscore_side] UNIQUE ([game_pk],[payload_sha256],[side])
);
GO
CREATE TABLE [baseball].[BatterBoxscore] (
    [game_pk] int NOT NULL,
    [payload_sha256] char(64) NOT NULL,
    [team_id] int NOT NULL,
    [player_id] int NOT NULL,
    [plate_appearances] int NULL,
    [at_bats] int NULL,
    [runs] int NULL,
    [hits] int NULL,
    [doubles] int NULL,
    [triples] int NULL,
    [home_runs] int NULL,
    [rbi] int NULL,
    [walks] int NULL,
    [intentional_walks] int NULL,
    [strikeouts] int NULL,
    [hit_by_pitch] int NULL,
    [sac_flies] int NULL,
    [sac_bunts] int NULL,
    [stolen_bases] int NULL,
    [caught_stealing] int NULL,
    [ground_into_double_play] int NULL,
    [left_on_base] int NULL,
    CONSTRAINT [PK_BatterBoxscore] PRIMARY KEY ([game_pk],[payload_sha256],[team_id],[player_id]),
    CONSTRAINT [FK_BatterBoxscore_Revision] FOREIGN KEY ([game_pk],[payload_sha256]) REFERENCES [baseball].[GameBoxscoreRevision] ([game_pk],[payload_sha256]),
    CONSTRAINT [FK_BatterBoxscore_Player] FOREIGN KEY ([game_pk],[payload_sha256],[team_id],[player_id]) REFERENCES [baseball].[PlayerGameSnapshot] ([game_pk],[payload_sha256],[team_id],[player_id])
);
GO
CREATE TABLE [baseball].[PitcherBoxscore] (
    [game_pk] int NOT NULL,
    [payload_sha256] char(64) NOT NULL,
    [team_id] int NOT NULL,
    [player_id] int NOT NULL,
    [games_started] int NULL,
    [batters_faced] int NULL,
    [runs] int NULL,
    [earned_runs] int NULL,
    [hits] int NULL,
    [home_runs] int NULL,
    [walks] int NULL,
    [intentional_walks] int NULL,
    [strikeouts] int NULL,
    [hit_batsmen] int NULL,
    [number_of_pitches] int NULL,
    [pitches_thrown] int NULL,
    [balls] int NULL,
    [strikes] int NULL,
    [wild_pitches] int NULL,
    [balks] int NULL,
    [outs_recorded] int NULL,
    CONSTRAINT [PK_PitcherBoxscore] PRIMARY KEY ([game_pk],[payload_sha256],[team_id],[player_id]),
    CONSTRAINT [FK_PitcherBoxscore_Revision] FOREIGN KEY ([game_pk],[payload_sha256]) REFERENCES [baseball].[GameBoxscoreRevision] ([game_pk],[payload_sha256]),
    CONSTRAINT [FK_PitcherBoxscore_Player] FOREIGN KEY ([game_pk],[payload_sha256],[team_id],[player_id]) REFERENCES [baseball].[PlayerGameSnapshot] ([game_pk],[payload_sha256],[team_id],[player_id])
);
GO
CREATE VIEW [baseball].[CurrentTeamGameSnapshot] AS
SELECT x.*, g.season, g.game_type, g.official_date, g.scheduled_start_utc
FROM [baseball].[TeamGameSnapshot] x
JOIN [baseball].[Game] g
  ON x.game_pk=g.game_pk AND x.payload_sha256=g.payload_sha256;
GO
CREATE VIEW [baseball].[CurrentPlayerGameSnapshot] AS
SELECT x.*, g.season, g.game_type, g.official_date, g.scheduled_start_utc
FROM [baseball].[PlayerGameSnapshot] x
JOIN [baseball].[Game] g
  ON x.game_pk=g.game_pk AND x.payload_sha256=g.payload_sha256;
GO
CREATE VIEW [baseball].[CurrentVenueGameSnapshot] AS
SELECT x.*, g.season, g.game_type, g.official_date, g.scheduled_start_utc
FROM [baseball].[VenueGameSnapshot] x
JOIN [baseball].[Game] g
  ON x.game_pk=g.game_pk AND x.payload_sha256=g.payload_sha256;
GO
CREATE VIEW [baseball].[TeamGameStats] AS
SELECT x.*, g.season, g.game_type, g.official_date, g.scheduled_start_utc
FROM [baseball].[TeamBoxscore] x
JOIN [baseball].[Game] g
  ON x.game_pk=g.game_pk AND x.payload_sha256=g.payload_sha256;
GO
CREATE VIEW [baseball].[BatterGameStats] AS
SELECT x.*, g.season, g.game_type, g.official_date, g.scheduled_start_utc
FROM [baseball].[BatterBoxscore] x
JOIN [baseball].[Game] g
  ON x.game_pk=g.game_pk AND x.payload_sha256=g.payload_sha256;
GO
CREATE VIEW [baseball].[PitcherGameStats] AS
SELECT x.*, g.season, g.game_type, g.official_date, g.scheduled_start_utc
FROM [baseball].[PitcherBoxscore] x
JOIN [baseball].[Game] g
  ON x.game_pk=g.game_pk AND x.payload_sha256=g.payload_sha256;
GO
CREATE VIEW [baseball].[BoxscoreCoverage] AS
SELECT g.game_pk,g.season,g.game_type,g.official_date,g.payload_sha256,
       CAST(CASE WHEN b.game_pk IS NULL THEN 0 ELSE 1 END AS bit) AS materialized,
       b.team_count,b.player_count,b.venue_count,b.batter_count,b.pitcher_count,
       b.materialized_at_utc
FROM [baseball].[Game] g
LEFT JOIN [baseball].[GameBoxscoreRevision] b
  ON g.game_pk=b.game_pk AND g.payload_sha256=b.payload_sha256;
