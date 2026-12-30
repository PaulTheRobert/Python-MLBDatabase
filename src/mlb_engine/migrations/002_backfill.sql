-- Immutable schedule discovery scope and durable game-level processing checkpoints.
CREATE TABLE [raw].[BackfillJob] (
    [job_name] nvarchar(64) NOT NULL PRIMARY KEY,
    [start_date] date NOT NULL,
    [end_date] date NOT NULL,
    [game_type] varchar(2) NOT NULL,
    [discovered_at_utc] datetime2(6) NOT NULL DEFAULT SYSUTCDATETIME(),
    CONSTRAINT [CK_BackfillJob_dates] CHECK ([start_date] <= [end_date])
);
GO
CREATE TABLE [raw].[BackfillGame] (
    [job_name] nvarchar(64) NOT NULL,
    [game_pk] int NOT NULL,
    [schedule_date] date NOT NULL,
    [game_type] varchar(2) NOT NULL,
    [source_status] nvarchar(128) NOT NULL,
    [is_eligible] bit NOT NULL,
    [status] varchar(16) NOT NULL,
    [attempt_count] int NOT NULL DEFAULT 0,
    [last_attempt_utc] datetime2(6) NULL,
    [completed_at_utc] datetime2(6) NULL,
    [payload_sha256] char(64) NULL,
    [disposition] varchar(16) NULL,
    [last_error] nvarchar(1000) NULL,
    CONSTRAINT [PK_BackfillGame] PRIMARY KEY ([job_name], [game_pk]),
    CONSTRAINT [FK_BackfillGame_Job] FOREIGN KEY ([job_name]) REFERENCES [raw].[BackfillJob] ([job_name]),
    CONSTRAINT [CK_BackfillGame_status] CHECK (
        ([is_eligible] = 0 AND [status] = 'excluded')
        OR ([is_eligible] = 1 AND [status] IN ('pending','loaded','skipped','failed'))
    ),
    CONSTRAINT [CK_BackfillGame_attempts] CHECK ([attempt_count] >= 0)
);
CREATE INDEX [IX_BackfillGame_next] ON [raw].[BackfillGame] ([job_name], [status], [schedule_date], [game_pk]);
GO
CREATE VIEW [raw].[BackfillProgress] AS
SELECT j.job_name, j.start_date, j.end_date, j.game_type, j.discovered_at_utc,
       COUNT_BIG(g.game_pk) AS discovered,
       SUM(CAST(CASE WHEN g.is_eligible=1 THEN 1 ELSE 0 END AS bigint)) AS eligible,
       SUM(CAST(CASE WHEN g.status='pending' THEN 1 ELSE 0 END AS bigint)) AS pending,
       SUM(CAST(CASE WHEN g.status='loaded' THEN 1 ELSE 0 END AS bigint)) AS loaded,
       SUM(CAST(CASE WHEN g.status='skipped' THEN 1 ELSE 0 END AS bigint)) AS skipped,
       SUM(CAST(CASE WHEN g.status='failed' THEN 1 ELSE 0 END AS bigint)) AS failed,
       SUM(CAST(CASE WHEN g.status='excluded' THEN 1 ELSE 0 END AS bigint)) AS excluded
FROM [raw].[BackfillJob] j
LEFT JOIN [raw].[BackfillGame] g ON g.job_name=j.job_name
GROUP BY j.job_name, j.start_date, j.end_date, j.game_type, j.discovered_at_utc;
