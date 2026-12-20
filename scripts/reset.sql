-- Wipes all firms, payments and idempotency keys and restarts the ids.
-- Followed by seed.sql (make reset). Keys go too: after a reset an old key
-- must run its batch again, not be answered as a replay of a wiped one.

TRUNCATE payments, firms, idempotency_keys RESTART IDENTITY;
