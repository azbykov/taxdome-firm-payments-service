# Payment diagrams

The [architecture diagram](architecture.png) shows the route from a client through
nginx and two stateless FastAPI instances to the shared PostgreSQL database.

## One batch

![Validation, optional key claim, ordered firm locks, balance checks, writes and atomic commit](transaction.png)

The key is optional. A committed key with the same batch returns `201` as a replay;
the same key with another batch returns `409`. A new batch proceeds through the
firm locks. Rejected or failed batches roll back; a successful commit includes
the key, payment rows and balances together.

Both images have editable [architecture](architecture.d2) and
[transaction](transaction.d2) D2 sources. Regenerate them with the D2 CLI or
the `@d2lang/d2` package (`d2-svg`), then export PNG for the README.
