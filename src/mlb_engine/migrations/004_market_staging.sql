-- Provider-owned observations only; never joined to canonical MLB games here.
IF SCHEMA_ID(N'market') IS NULL EXEC(N'CREATE SCHEMA [market]');
GO
CREATE TABLE [market].[SourceImport] (
    [provider] varchar(24) NOT NULL,
    [source_sha256] char(64) NOT NULL,
    [relative_path] nvarchar(512) NOT NULL,
    [size_bytes] bigint NOT NULL,
    [parser_spec] varchar(40) NOT NULL,
    [imported_at_utc] datetime2(6) NOT NULL,
    [event_count] int NOT NULL,
    [quote_count] int NOT NULL,
    [rejection_count] int NOT NULL,
    [summary_json] nvarchar(max) NOT NULL,
    CONSTRAINT [PK_MarketSourceImport] PRIMARY KEY ([provider], [source_sha256]),
    CONSTRAINT [CK_MarketSourceImport_provider] CHECK ([provider] IN ('fastballapi','sbr_bulk')),
    CONSTRAINT [CK_MarketSourceImport_counts] CHECK ([size_bytes] > 0 AND [event_count] > 0
        AND [quote_count] > 0 AND [rejection_count] >= 0)
);
GO
CREATE TABLE [market].[SourceEvent] (
    [provider] varchar(24) NOT NULL,
    [source_sha256] char(64) NOT NULL,
    [event_ordinal] int NOT NULL,
    [source_locator] varchar(128) NOT NULL,
    [provider_event_id] nvarchar(128) NULL,
    [provider_game_date] date NOT NULL,
    [provider_start_utc] datetime2(6) NOT NULL,
    [home_team] nvarchar(128) NOT NULL,
    [away_team] nvarchar(128) NOT NULL,
    CONSTRAINT [PK_MarketSourceEvent] PRIMARY KEY ([provider], [source_sha256], [event_ordinal]),
    CONSTRAINT [FK_MarketSourceEvent_import] FOREIGN KEY ([provider], [source_sha256])
        REFERENCES [market].[SourceImport] ([provider], [source_sha256]),
    CONSTRAINT [CK_MarketSourceEvent_ordinal] CHECK ([event_ordinal] > 0),
    CONSTRAINT [CK_MarketSourceEvent_development] CHECK ([provider_game_date] < '20250101'
        AND [provider_start_utc] < '20250101'),
    CONSTRAINT [CK_MarketSourceEvent_id] CHECK (
        ([provider] = 'fastballapi' AND [provider_event_id] IS NOT NULL) OR
        ([provider] = 'sbr_bulk' AND [provider_event_id] IS NULL))
);
GO
CREATE TABLE [market].[SourceMoneyline] (
    [provider] varchar(24) NOT NULL,
    [source_sha256] char(64) NOT NULL,
    [quote_ordinal] int NOT NULL,
    [event_ordinal] int NOT NULL,
    [bookmaker] nvarchar(128) NOT NULL,
    [quote_kind] varchar(24) NOT NULL,
    [captured_utc] datetime2(6) NULL,
    [home_price_american] int NOT NULL,
    [away_price_american] int NOT NULL,
    CONSTRAINT [PK_MarketSourceMoneyline] PRIMARY KEY ([provider], [source_sha256], [quote_ordinal]),
    CONSTRAINT [FK_MarketSourceMoneyline_event] FOREIGN KEY ([provider], [source_sha256], [event_ordinal])
        REFERENCES [market].[SourceEvent] ([provider], [source_sha256], [event_ordinal]),
    CONSTRAINT [CK_MarketSourceMoneyline_ordinal] CHECK ([quote_ordinal] > 0),
    CONSTRAINT [CK_MarketSourceMoneyline_prices] CHECK (
        ([home_price_american] <= -100 OR [home_price_american] >= 100) AND
        ([away_price_american] <= -100 OR [away_price_american] >= 100)),
    CONSTRAINT [CK_MarketSourceMoneyline_timing] CHECK (
        ([provider] = 'fastballapi' AND [quote_kind] = 'snapshot' AND [captured_utc] IS NOT NULL) OR
        ([provider] = 'sbr_bulk' AND [quote_kind] IN ('opening_untimed','current_untimed')
            AND [captured_utc] IS NULL))
);
-- A source file is immutable; overlapping observations in different files are
-- deliberately kept as separate evidence until cross-file reconciliation.
CREATE UNIQUE INDEX [UX_MarketSourceMoneyline_grain] ON [market].[SourceMoneyline]
    ([provider], [source_sha256], [event_ordinal], [bookmaker], [quote_kind], [captured_utc]);
GO
CREATE VIEW [market].[StagingCoverage] AS
SELECT e.[provider], YEAR(e.[provider_game_date]) AS [season], m.[quote_kind],
       COUNT_BIG(*) AS [paired_quotes], COUNT_BIG(m.[captured_utc]) AS [timestamped_quotes],
       COUNT(DISTINCT m.[bookmaker]) AS [bookmakers]
FROM [market].[SourceMoneyline] m
JOIN [market].[SourceEvent] e ON e.[provider] = m.[provider]
    AND e.[source_sha256] = m.[source_sha256] AND e.[event_ordinal] = m.[event_ordinal]
GROUP BY e.[provider], YEAR(e.[provider_game_date]), m.[quote_kind];
