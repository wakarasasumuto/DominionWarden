# Migrations

`schema.sql` is schema version 1. Any later change goes in a numbered file here:

    002_add_something.sql
    003_another_change.sql

Files are applied in numeric order, each inside a transaction, and only if their number is
higher than `PRAGMA user_version`. The version is bumped automatically after each file.
