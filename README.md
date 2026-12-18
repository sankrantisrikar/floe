# Floe

**Atomic tables on plain files.**

Floe is a table format for data lakes, written from first principles: a metadata layer that turns a folder of immutable Parquet files into a table with atomic commits. It is an independent implementation of ideas from the Apache Iceberg table spec and the Delta Lake paper, and is not compatible with either.

Work in progress. See [DESIGN.md](DESIGN.md) for the design and its current status.

```
make install
make test
```
