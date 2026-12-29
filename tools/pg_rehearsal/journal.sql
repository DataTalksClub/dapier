BEGIN;

CREATE TABLE dapier_v1.stream_shards (
    source text NOT NULL,
    shard text NOT NULL,
    parents text[] NOT NULL,
    captured_through numeric(40,0),
    applied_through numeric(40,0),
    closed boolean NOT NULL DEFAULT false,
    trimmed boolean NOT NULL DEFAULT false,
    PRIMARY KEY (source, shard)
);

-- JSON preserves escaped NULs in the original Streams API images. Only the
-- replay into items converts them to the snapshot's JSONB representation.
CREATE TABLE dapier_v1.stream_records (
    source text NOT NULL,
    shard text NOT NULL,
    sequence_number numeric(40,0) NOT NULL CHECK (sequence_number > 0),
    event_name text NOT NULL CHECK (event_name IN ('INSERT', 'MODIFY', 'REMOVE')),
    keys json NOT NULL,
    new_image json,
    old_image json,
    ttl_removal boolean NOT NULL,
    PRIMARY KEY (source, shard, sequence_number),
    FOREIGN KEY (source, shard) REFERENCES dapier_v1.stream_shards
);

CREATE TABLE dapier_v1.reverse_journal (
    position bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source text NOT NULL,
    old_image jsonb,
    old_escaped boolean,
    new_image jsonb,
    new_escaped boolean,
    CHECK (old_image IS NOT NULL OR new_image IS NOT NULL)
);

CREATE OR REPLACE FUNCTION dapier_v1.lock_reverse_journal() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF current_setting('dapier.reverse_journal', true) IS DISTINCT FROM 'off' THEN
        IF TG_OP = 'TRUNCATE' THEN
            RAISE EXCEPTION 'TRUNCATE cannot be recorded by the reverse journal';
        END IF;
        -- Acquire before mutating rows. Position allocation and commit are
        -- serialized until the transaction ends, even for disjoint item keys.
        PERFORM pg_advisory_xact_lock(529005, 1);
    ELSIF NOT pg_has_role(current_user, (SELECT relowner FROM pg_class
            WHERE oid = 'dapier_v1.items'::regclass), 'MEMBER') THEN
        -- Any login may change the setting. Only the owner's copy tools may use it.
        RAISE EXCEPTION 'only the table owner can switch the reverse journal off'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NULL;
END;
$$;

-- Runs as its owner: services write rows but have no access to the journal itself.
CREATE OR REPLACE FUNCTION dapier_v1.record_reverse_journal() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF current_setting('dapier.reverse_journal', true) = 'off' THEN
        RETURN NULL;
    END IF;

    IF TG_OP = 'UPDATE' AND (OLD.source, OLD.pk, OLD.sk) <> (NEW.source, NEW.pk, NEW.sk) THEN
        INSERT INTO dapier_v1.reverse_journal (source, old_image, old_escaped)
        VALUES (OLD.source, OLD.item, OLD.nul_escaped);
        INSERT INTO dapier_v1.reverse_journal (source, new_image, new_escaped)
        VALUES (NEW.source, NEW.item, NEW.nul_escaped);
    ELSIF TG_OP = 'INSERT' THEN
        INSERT INTO dapier_v1.reverse_journal (source, new_image, new_escaped)
        VALUES (NEW.source, NEW.item, NEW.nul_escaped);
    ELSIF TG_OP = 'DELETE' THEN
        INSERT INTO dapier_v1.reverse_journal (source, old_image, old_escaped)
        VALUES (OLD.source, OLD.item, OLD.nul_escaped);
    ELSE
        INSERT INTO dapier_v1.reverse_journal (source, old_image, old_escaped, new_image, new_escaped)
        VALUES (NEW.source, OLD.item, OLD.nul_escaped, NEW.item, NEW.nul_escaped);
    END IF;
    RETURN NULL;
END;
$$;

-- Row triggers on the partitioned table are cloned to all partitions.
CREATE TRIGGER record_reverse_journal
AFTER INSERT OR UPDATE OR DELETE ON dapier_v1.items
FOR EACH ROW EXECUTE FUNCTION dapier_v1.record_reverse_journal();

-- Statement triggers only run on the named relation. Cover writes and
-- truncates addressed directly to a partition as well as to the parent.
DO $$
DECLARE
    relation regclass;
BEGIN
    FOR relation IN SELECT relid FROM pg_partition_tree('dapier_v1.items') LOOP
        EXECUTE format(
            'CREATE TRIGGER lock_reverse_journal BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE
             ON %s FOR EACH STATEMENT EXECUTE FUNCTION dapier_v1.lock_reverse_journal()',
             relation
        );
    END LOOP;
END;
$$;

COMMIT;
