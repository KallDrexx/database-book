# Reference implementation (private)

`byodb.py` is the private reference implementation of ByoDB, written in Python 3
(standard library only). It exists to verify the test harness in `harness/`:
every chapter's tests must pass against it, and fail against deliberately broken
variants. It is **not** reader-facing material; the book text must never refer to it.

Run the harness against it:

    python3 harness/run.py --cmd "python3 reference/byodb.py" --chapter 1

It grows chapter by chapter, alongside the harness.
