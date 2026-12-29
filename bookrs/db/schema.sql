-- BookRS-Platform schema.
--
-- Column types and sizes follow measurements against real Koha
-- catalogues. Where a measured maximum exists it is noted, with
-- headroom above it.

-- Trigram matching for the exact/keyword endpoint, and accent-blind
-- comparison. Both ship with the stock postgres image, so a library
-- deploying this does not need a custom one.
--
-- unaccent matters more than it might appear: a patron searching
-- "mythologie grecque" should find "La mythologie Grecque", and in a
-- predominantly French catalogue accent-sensitive matching is the
-- difference between finding a record and not.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS unaccent;

-- unaccent() is STABLE, not IMMUTABLE, because its dictionary can be
-- changed at runtime -- so it cannot be used in an index expression
-- directly. This wrapper asserts immutability, which is true as long as
-- the dictionary is left alone. Standard practice, but worth stating:
-- changing the unaccent dictionary would silently corrupt the index.
CREATE OR REPLACE FUNCTION public.immutable_unaccent(text)
RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT AS
$$ SELECT public.unaccent('public.unaccent', $1) $$;

-- ---------------------------------------------------------------
-- sources: one row per integrated library system.
--
-- Every deployment serves exactly one library, but provenance is kept
-- so a record can always be traced back to the endpoint it came from,
-- and so a second source can be added without migration.
-- ---------------------------------------------------------------
CREATE TABLE sources (
    id              SERIAL PRIMARY KEY,
    name            VARCHAR(120)  NOT NULL,
    base_url        TEXT          NOT NULL,
    -- Operator-supplied. Never derived from the endpoint's advertised
    -- baseURL, which Koha reports incorrectly (docs section 2.3).
    metadata_prefix VARCHAR(32)   NOT NULL DEFAULT 'marc21',
    marc_flavour    VARCHAR(16),  -- detected, not configured
    last_harvest    TIMESTAMPTZ,
    -- Carried forward between runs so a sudden loss of holdings is
    -- treated as a configuration regression (docs section 12.1).
    last_had_items  BOOLEAN,
    -- Extra request headers this endpoint needs, as {"Name": "value"}.
    -- An endpoint behind a reverse proxy that routes by Host is
    -- unreachable without one, and a scheduled run has no other way to
    -- learn that: the request times out rather than failing, which
    -- reads as the library being down.
    request_headers JSONB         NOT NULL DEFAULT '{}'::jsonb,
    -- Where the last ratings read reached: Koha's own NOW() at its start,
    -- as Koha reported it, so the next read of changes asks for what was
    -- stamped since in the same clock (migration 7).
    ratings_watermark    TIMESTAMP,
    -- When the last full ratings read finished. A read of changes cannot
    -- see removals; --full-every reads everything once this is old enough.
    ratings_full_read_at TIMESTAMPTZ,
    -- The same two for the catalogue (migration 8): a read of changes asks
    -- for records, publication details or copies stamped since; only a
    -- full read sees a record removed, and marks it deleted.
    catalogue_watermark    TIMESTAMP,
    catalogue_full_read_at TIMESTAMPTZ,
    UNIQUE (base_url, metadata_prefix)
);

-- ---------------------------------------------------------------
-- works: the bibliographic record.
--
-- What the recommendation engine reasons about. One embedding and one
-- factor row per work, regardless of how many physical copies exist.
-- ---------------------------------------------------------------
CREATE TABLE works (
    id               BIGSERIAL PRIMARY KEY,
    source_id        INTEGER      NOT NULL REFERENCES sources(id) ON DELETE CASCADE,

    -- The full OAI identifier ("KOHA-OAI-TEST:1"), not the bare
    -- biblionumber: GetRecord requires the full form, and the archiveID
    -- prefix is operator-configurable. Unique within a source in both
    -- reference corpora (436/436 and 4849/4849).
    source_record_id VARCHAR(255) NOT NULL,

    title            TEXT         NOT NULL DEFAULT '',   -- measured max 391
    -- The same title in its other script, from a linked MARC 880.
    -- Kept alongside rather than instead: the embedder needs the form
    -- carrying language, search needs both, and which of the two is a
    -- romanisation depends on the cataloguing agency rather than on
    -- the field number.
    title_alternate  TEXT         NOT NULL DEFAULT '',
    -- The series as the library recorded it (MARC 490/440 $a, then $v),
    -- read from Koha's biblio.seriestitle and biblioitems.volume
    -- (migration 12).
    series           TEXT         NOT NULL DEFAULT '',
    publisher        VARCHAR(255)          DEFAULT '',   -- measured max 199
    publication_year SMALLINT,

    -- TEXT rather than VARCHAR: a 520 summary reached 3,284 characters
    -- and a 505 contents note 1,417. Both exceed SBERT's input window
    -- and will need truncation at embedding time, not storage time.
    summary          TEXT         NOT NULL DEFAULT '',
    contents         TEXT         NOT NULL DEFAULT '',

    -- Arrays rather than join tables. These are read whole, never
    -- queried individually, and a join table for a field with a
    -- measured maximum of 15 entries buys nothing.
    authors          TEXT[]       NOT NULL DEFAULT '{}', -- max 15 per work
    subjects         TEXT[]       NOT NULL DEFAULT '{}', -- max 51 per work
    isbns            VARCHAR(13)[] NOT NULL DEFAULT '{}',-- max 9 per work
    -- VARCHAR, not CHAR: PostgreSQL pads CHAR to its declared width and
    -- the driver returns the padding, so a value shorter than the width
    -- compares equal in SQL but unequal in Python. MARC language codes
    -- are three characters, but malformed two-character ISO 639-1 codes
    -- do occur in real catalogues.
    languages        VARCHAR(3)[] NOT NULL DEFAULT '{}', -- max 3 per work

    -- Which MARC field each value came from. A wrong title is far
    -- easier to diagnose when the record says it came from 200$a.
    provenance       JSONB        NOT NULL DEFAULT '{}',

    -- MARC 005 for MARC21, absent under UNIMARC. Used to decide whether
    -- a re-harvested record needs re-embedding: circulation bumps the
    -- OAI datestamp without changing bibliographic content, so
    -- re-embedding on datestamp alone would be enormously wasteful
    -- (docs section 9.2).
    marc_005         VARCHAR(20),
    -- VARCHAR for the same reason as languages above. A SHA-256 digest
    -- is always 64 characters so production data would never trigger the
    -- padding, but a column whose correctness depends on every value
    -- exactly filling its width is a trap: any shorter value would
    -- silently never match, and every record would look modified
    -- forever.
    content_hash     VARCHAR(64),  -- bibliography only; governs re-embedding
    -- Holdings only. Kept separate because the two change independently:
    -- a checkout moves the items and not the bibliography, and a
    -- catalogue correction does the reverse. One combined hash would
    -- either re-embed the catalogue on every loan or leave availability
    -- stale between full syncs.
    items_hash       VARCHAR(64),

    first_seen       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    last_seen        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    deleted_at       TIMESTAMPTZ,

    UNIQUE (source_id, source_record_id)
);

-- ISBN is the entity-resolution key but NOT unique: 52 ISBNs in the
-- UNIMARC corpus are shared by 111 works, and inspection confirms these
-- are genuine duplicate catalogue records (same title, author, year and
-- publisher under two biblionumbers) rather than distinct works. One
-- pair differs only by a missing space in the title and a differently
-- recorded publisher -- which a title+author key would miss and ISBN
-- catches. Hence a plain index, and merging handled in application code.
CREATE INDEX works_isbns_idx     ON works USING GIN (isbns);
CREATE INDEX works_subjects_idx  ON works USING GIN (subjects);
CREATE INDEX works_authors_idx   ON works USING GIN (authors);
CREATE INDEX works_source_idx    ON works (source_id) WHERE deleted_at IS NULL;
-- The works withdrawn from the catalogue, which the API masks
-- (migration 9).
CREATE INDEX works_withdrawn_idx ON works (deleted_at) WHERE deleted_at IS NOT NULL;

-- ---------------------------------------------------------------
-- items: the physical copy.
--
-- Real-time inventory, deliberately outside the ML pipeline. A work
-- may have none: 25 of 436 MARC21 records had zero holdings, which is
-- normal for on-order titles, electronic resources and catalogue-only
-- entries (docs section 8.1).
-- ---------------------------------------------------------------
CREATE TABLE items (
    id             BIGSERIAL PRIMARY KEY,
    work_id        BIGINT       NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    barcode        VARCHAR(64),
    owning_branch  VARCHAR(32),  -- 952$a / 995$c -- note the subfield differs
    holding_branch VARCHAR(32),  -- 952$b / 995$b -- an item can be held elsewhere
    location       VARCHAR(120),
    call_number    VARCHAR(120),
    item_type      VARCHAR(32),  -- governs loanability; not every type circulates
    -- Present only while on loan. Absence means available.
    due_date       DATE,
    -- 952$l, cumulative issues. MARC21 only: Koha's default UNIMARC
    -- framework does not map it (docs section 10.8).
    issue_count    INTEGER,
    -- Koha's items.ccode: where a library records genre on the shelf
    -- (migration 8). The UCSD fixture puts the thesis's genres there.
    collection     VARCHAR(80),
    last_seen      TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE INDEX items_work_idx    ON items (work_id);
CREATE INDEX items_barcode_idx ON items (barcode);

-- ---------------------------------------------------------------
-- ratings: patron ratings read from the ILS.
--
-- Koha collects these natively (OpacStarRatings defaults to enabled)
-- and stores (borrowernumber, biblionumber, rating_value). They are
-- NOT in the MARC record and do not arrive via OAI-PMH, so this table
-- is populated through a separate REST channel (docs section 11).
--
-- How much data exists varies entirely by deployment and is measured at
-- setup rather than assumed.
-- ---------------------------------------------------------------
CREATE TABLE ratings (
    source_id    INTEGER     NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    patron_ref   VARCHAR(64) NOT NULL,   -- opaque; never a name or card number
    work_id      BIGINT      NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    rating       SMALLINT    NOT NULL CHECK (rating BETWEEN 1 AND 5),
    rated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- Whether the same patron also wrote a review of the work. The fact
    -- only: the text is never read (migration 3).
    reviewed     BOOLEAN     NOT NULL DEFAULT false,
    PRIMARY KEY (source_id, patron_ref, work_id)
);

CREATE INDEX ratings_work_idx ON ratings (work_id);

-- ---------------------------------------------------------------
-- embeddings: one vector per work.
--
-- REAL[] rather than a native vector type. pgvector is not present in
-- the stock postgres image, and adopting it would mean asking a
-- library's IT staff to run a non-standard image for a capability not
-- yet needed: one query vector against 5,284 stored vectors is well
-- under a millisecond in NumPy, and against 300,000 is roughly 30 ms.
-- (Measured: the full all-pairs matrix over 5,284 works takes 145 ms,
-- but that is not a query-time operation and does not scale -- all
-- pairs over 300,000 works would be 100 GB.) The vectors are the same
-- numbers either way, so moving to pgvector later is a migration
-- rather than a redesign.
--
-- Vectors are L2-normalised at generation, so a dot product is cosine
-- similarity and no scaling is needed at query time.
-- ---------------------------------------------------------------
CREATE TABLE embeddings (
    work_id          BIGINT      PRIMARY KEY REFERENCES works(id) ON DELETE CASCADE,
    vector           REAL[]      NOT NULL,
    dimensions       SMALLINT    NOT NULL,

    -- Which model and which composition produced this vector. A change
    -- to either makes stored vectors incomparable to new ones, and
    -- mixing two vector spaces produces plausible nonsense rather than
    -- an error -- the same failure the ingestion mapper version guards
    -- against, one layer up.
    model            VARCHAR(120) NOT NULL,
    embedder_version SMALLINT     NOT NULL,

    -- The content hash the vector was generated from. Re-embedding is
    -- needed when this no longer matches the work's current hash.
    source_hash      VARCHAR(64)  NOT NULL,

    -- Roughly a third of both reference corpora have nothing but a
    -- title to encode (29.4% MARC21, 38.5% UNIMARC). Recorded so the
    -- ranking layer can weigh a title-only vector differently rather
    -- than treating it as equivalent evidence.
    is_title_only    BOOLEAN      NOT NULL DEFAULT FALSE,

    created_at       TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- Finds work needing (re-)embedding: a model change, a version bump, or
-- a source record whose bibliography moved.
CREATE INDEX embeddings_staleness_idx
    ON embeddings (model, embedder_version, source_hash);
CREATE INDEX embeddings_title_only_idx
    ON embeddings (is_title_only) WHERE is_title_only;
-- The API's look at what changed (migration 9, bookrs/api/vectors.py):
-- the newest embedding, without reading them all.
CREATE INDEX embeddings_created_at_idx ON embeddings (created_at);

-- ---------------------------------------------------------------
-- Search indexes.
--
-- Trigram rather than full-text search: a catalogue holds many
-- languages (the UNIMARC reference corpus is 87.6% French with English,
-- Greek, Arabic and others alongside), and a tsvector needs a language
-- configuration chosen per row. Trigrams are language-agnostic and also
-- tolerate the typos that real catalogues contain -- one reference
-- record reads "Le beau chardond'Ali Boron", missing a space.
-- ---------------------------------------------------------------
CREATE INDEX works_title_trgm_idx
    ON works USING GIN (public.immutable_unaccent(lower(title)) gin_trgm_ops);

-- The alternate script is searched on exactly the same terms, so a
-- patron may type either representation and find the record.
CREATE INDEX works_title_alternate_trgm_idx
    ON works USING GIN (public.immutable_unaccent(lower(title_alternate)) gin_trgm_ops);

-- Authors are an array; the index covers them joined, which is what a
-- patron types -- they search for a name, not for one array element.
--
-- array_to_string is STABLE rather than IMMUTABLE, because converting a
-- value to text can depend on session settings, so it cannot appear in
-- an index expression. This wrapper does the join and the accent
-- folding together and asserts immutability, which holds for text[].
--
-- References inside the body must be schema-qualified. PostgreSQL
-- inlines an SQL function into the index expression, and resolves names
-- during inlining against a restricted search_path -- so an unqualified
-- call that works everywhere else fails at CREATE INDEX with
-- "function does not exist", despite the function plainly existing.
CREATE OR REPLACE FUNCTION public.searchable_authors(text[])
RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT AS
$$ SELECT public.immutable_unaccent(lower(array_to_string($1, ' '))) $$;

CREATE INDEX works_authors_trgm_idx
    ON works USING GIN (public.searchable_authors(authors) gin_trgm_ops);

-- ---------------------------------------------------------------
-- loans: per-patron borrowing history.
--
-- The collaborative-filtering signal. Item-level checkout totals arrive
-- through OAI-PMH (MARC 952$l) but are aggregate -- "borrowed 47 times"
-- cannot be factorised -- so this comes from the ILS REST API instead.
--
-- patron_ref is an HMAC of the library's patron identifier, keyed on a
-- per-deployment secret. The same patron always maps to the same
-- reference, so the factorisation is unaffected, but this database
-- holds nothing that identifies a person. It is pseudonymisation rather
-- than anonymisation: anyone with both the secret and the library's own
-- database could re-identify. A library still has to decide whether to
-- hold borrowing history at all -- many deliberately purge it.
-- ---------------------------------------------------------------
CREATE TABLE loans (
    id            BIGSERIAL PRIMARY KEY,
    source_id     INTEGER     NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    work_id       BIGINT      NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    patron_ref    VARCHAR(64) NOT NULL,   -- opaque; never a name or card number

    -- The ILS's own checkout identifier, so a re-harvest updates rather
    -- than duplicates. A loan is not unique on (patron, work): the same
    -- patron borrowing the same book twice is two loans, and the repeat
    -- is a stronger signal than either alone.
    source_loan_id BIGINT     NOT NULL,

    checked_out_at TIMESTAMPTZ,
    checked_in_at  TIMESTAMPTZ,
    renewals       SMALLINT   NOT NULL DEFAULT 0,

    first_seen     TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen      TIMESTAMPTZ NOT NULL DEFAULT now(),

    UNIQUE (source_id, source_loan_id)
);

CREATE INDEX loans_work_idx   ON loans (work_id);
CREATE INDEX loans_patron_idx ON loans (patron_ref);
-- Building a user-item matrix reads every loan for a source at once.
CREATE INDEX loans_matrix_idx ON loans (source_id, patron_ref, work_id);

-- ---------------------------------------------------------------
-- work_factors: latent factors from circulation, or from ratings.
--
-- Item factors only. User factors would enable personalised
-- recommendations, which need to know which patron is asking -- and
-- this service is anonymous by design, so storing a behavioural profile
-- per patron would mean holding sensitive data for a feature that does
-- not exist.
--
-- Coverage is partial by nature. A work needs at least two borrowers
-- before it carries any co-occurrence signal, and a library's long tail
-- never reaches that. Works without a row here fall back to the
-- embedding layer, which is what the hybrid staging is for.
-- ---------------------------------------------------------------
CREATE TABLE work_factors (
    work_id            BIGINT      PRIMARY KEY REFERENCES works(id) ON DELETE CASCADE,
    vector             REAL[]      NOT NULL,
    dimensions         SMALLINT    NOT NULL,
    -- The same factors before normalising. Item-to-item similarity uses
    -- `vector`; folding a reader in uses these (migration 4).
    raw_vector         REAL[],

    -- Factors from different runs are not comparable: a change of
    -- dimensionality, confidence formula or algorithm puts them in a
    -- different space. Mixing two spaces produces plausible nonsense
    -- rather than an error, so the run is recorded and a change forces
    -- a refit.
    factoriser_version SMALLINT    NOT NULL,
    trained_at         TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- How much evidence backs this work's factors. A work with two
    -- borrowers and one with two hundred both get a vector; the ranking
    -- layer should weigh them differently.
    n_patrons          INTEGER     NOT NULL DEFAULT 0,

    -- What the factors were learned from: 'loans' or 'ratings'. The
    -- OPAC names it ("Readers also borrowed" is true of one and false
    -- of the other); NULL, on rows from before migration 5, claims
    -- neither.
    signal             TEXT        CHECK (signal IN ('loans', 'ratings'))
);

CREATE INDEX work_factors_version_idx ON work_factors (factoriser_version);
-- The latest refit, which the API checks for (migration 9).
CREATE INDEX work_factors_trained_at_idx ON work_factors (trained_at);
-- Popular in a genre: most-rated first (migration 11).
CREATE INDEX work_factors_n_patrons_idx ON work_factors (n_patrons DESC, work_id);

-- Each reader's vector from the last refit (migration 10), for "Readers
-- like you also liked". Unit length, 4-byte little-endian floats.
CREATE TABLE patron_factors (
    source_id   INTEGER     NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    patron_ref  VARCHAR(64) NOT NULL,
    vector      BYTEA       NOT NULL,
    n_ratings   INTEGER     NOT NULL,
    trained_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_id, patron_ref)
);

-- ---------------------------------------------------------------------
-- job_runs: what the built-in scheduler ran (bookrs/schedule.py).
--
-- One row per run. The scheduler reads it to decide when a job is next
-- due, so a restarted container does not run everything again at once;
-- /health reads it so a library can see that reading Koha and refitting
-- are still happening (migration 6). finished_at NULL marks a run that
-- was interrupted.
-- ---------------------------------------------------------------------
CREATE TABLE job_runs (
    id          BIGSERIAL   PRIMARY KEY,
    job         TEXT        NOT NULL,
    source_id   INTEGER,
    every       TEXT        NOT NULL,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    ok          BOOLEAN,
    detail      TEXT
);

CREATE INDEX job_runs_job_idx ON job_runs (job, source_id, started_at DESC);

-- ---------------------------------------------------------------------
-- highly_rated: "Highly rated in this library", the thesis's Trending
-- section (bookrs/recommend/highly_rated.py, migration 13). The best 200
-- books by mean rating x log(1 + ratings), 1,000 ratings or more, one
-- per author; rebuilt at each refit from the library's ratings.
-- ---------------------------------------------------------------------
CREATE TABLE highly_rated (
    source_id   INTEGER     NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    work_id     BIGINT      NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    mean_rating REAL        NOT NULL,
    n_ratings   INTEGER     NOT NULL,
    score       REAL        NOT NULL,
    built_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_id, work_id)
);
