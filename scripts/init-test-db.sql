-- Maintenance database for the test suite: each test session creates its own
-- payments_test_<random> next to it, migrates it and drops it at the end.
CREATE DATABASE payments_test OWNER app;
