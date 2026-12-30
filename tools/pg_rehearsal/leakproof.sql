-- Run as a superuser after schema.sql, and again whenever schema.sql ran: replacing the
-- function drops the mark. Row security applies its rules before any function that is not
-- marked, so without this every lookup by run, workflow or correlation reads the whole table.
-- The mark is right: the function only extracts a string and cannot raise an error about its input.
ALTER FUNCTION dapier_v1.item_key(jsonb, text, boolean) LEAKPROOF;
