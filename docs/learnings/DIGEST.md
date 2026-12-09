# {{PROJECT_NAME}} — Learnings digest

The standing rules distilled from the learnings log. **Agents read this index and the parts their work
touches instead of the log** (CLAUDE.md §8). The full log is `docs/learnings/README.md`. Each bullet ends
with its source entry's date, so `grep -n '### <date>' docs/learnings/README.md` finds the detail.

## Which parts to read

While the digest is short, the rules live in this file and every agent reads all of it. Once it passes
about 15 KB, split it into topic parts under `docs/learnings/digest/` (one file per heading below), keep
this file as the index, and list here which parts each kind of work reads, e.g.:
- **Every code PR:** `process.md` and `testing.md`.
- **Plus, by what the step touches:** `ui.md` for screens; `data.md` for persistence and migrations;
  `build.md` for the build, dependencies or packaging.

On the origin project a single 65 KB digest, read whole by every agent, was split this way: a screen PR
then read about 40 KB and a core PR about 34 KB.

**Maintenance:**
- A learnings entry that adds or changes a standing rule also updates the digest (or its part), in the
  same commit.
- Drop rules that a later entry supersedes, or that a script, hook or test now enforces.
- Keep each part under the guard's whole-read limit (48 KB by default).

<!-- Group bullets under short headings as they accumulate, e.g. Testing, UI and accessibility,
Data and migrations, Logging and privacy, Build and lint, Git and commits, Docs and process.
One imperative bullet per rule, naming the files or functions an agent would search for:
- Assert log lines filtered to the app's own logger; the framework writes its own lines [YYYY-MM-DD]
-->
