# Interview notes

[WALKTHROUGH.md](WALKTHROUGH.md) has the 15-minute tour and five longer questions with answers. This page is for practice.

## Answer these without notes or AI

1. Two writers claim version 8 at the same moment. What decides who wins, what does the loser do next, and why are two appends treated differently from two updates to one row? *Check against `floe/commit.py` and `floe/conflicts.py`.*
2. A writer sends its claim and the connection drops before the answer. Did the commit happen? How does Floe find out, and what would go wrong if it simply retried? *Check against bug 4 in [bugs-found.md](bugs-found.md).*
3. A plain folder of Parquet files beat Floe in every measurement. Why would anyone use a table format, and what would you change first to close the gap? *Check against [benchmarks.md](benchmarks.md).*

## Do not overclaim

- One machine and a local disk. S3 was never tested.
- Not compatible with Iceberg or Delta Lake, and not production software.
- The simulator shows that the generated schedules pass. It does not prove the protocol.
- 15,269 counts every simulation seed as one test. The ordinary suite has about a thousand.
- One bug hid from the first dashboard until December 23: time travel had never worked in the browser, although the API tests passed. It is a good story about testing where the user is.
