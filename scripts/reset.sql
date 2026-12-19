-- Wipes all firms and payments and restarts the ids. Followed by seed.sql (make reset).

TRUNCATE payments, firms RESTART IDENTITY;
