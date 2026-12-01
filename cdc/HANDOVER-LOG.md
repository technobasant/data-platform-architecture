# Handover log: the CDC and migration slice

The facilitator fills this in during the handover described in [`HANDOVER.md`](HANDOVER.md).
Copy it to a new file for each handover (`HANDOVER-LOG-<date>.md`) and leave this one blank.
Write what happened, not what should have happened. A help request is not a failure of the
engineer: it shows where a doc is thin.

| | |
|---|---|
| Date | |
| Engineer | engineer A (a name only with the engineer's permission) |
| Facilitator | |
| Environment | OS and version; Docker version and memory given to it; free disk at the start; commit of the repo (`git rev-parse --short HEAD`) |

## E1. Bring the stack up and run the quick rehearsal

| | |
|---|---|
| Start | |
| End | |
| Done-when met (yes/no) | |
| Time limit | none set; expected 15 to 25 minutes |
| Time limit met (yes/no) | |

Help requests (one row each):

| What was asked | Doc that should have answered it | Doc change made |
|---|---|---|
| | | |

Errors hit (command, message, what fixed it):

-

## E2. A planted break in the reconciliation suite

| | |
|---|---|
| Start | |
| End | |
| Break planted (missing event or one cent) | |
| Check the engineer named, and where | |
| Done-when met (yes/no) | |
| Time limit | none set; expected 20 minutes |
| Time limit met (yes/no) | |

Help requests (one row each):

| What was asked | Doc that should have answered it | Doc change made |
|---|---|---|
| | | |

Errors hit (command, message, what fixed it):

-

## E3. Cutover of one reader

| | |
|---|---|
| Start of the exercise | |
| Decision (clock started) | |
| First report answered by the platform (clock stopped) | |
| Elapsed | |
| Fixed time (as-of) the engineer chose | |
| Suite green for that time (yes/no) | |
| Done-when met (yes/no) | |
| Time limit | 15 minutes, from the decision (C9) |
| Time limit met (yes/no) | |

Help requests (one row each):

| What was asked | Doc that should have answered it | Doc change made |
|---|---|---|
| | | |

Errors hit (command, message, what fixed it):

-

## E4. Rollback

| | |
|---|---|
| Decision (clock started) | |
| First report answered by the replica (clock stopped) | |
| Elapsed | |
| Same answers as before the cutover (yes/no) | |
| Done-when met (yes/no) | |
| Time limit | 5 minutes, from the decision (C10) |
| Time limit met (yes/no) | |

Help requests (one row each):

| What was asked | Doc that should have answered it | Doc change made |
|---|---|---|
| | | |

Errors hit (command, message, what fixed it):

-

## E5. The slot is lost

| | |
|---|---|
| Start | |
| End | |
| Length of the gap the facilitator made | |
| Time from the new slot to a green suite | |
| Done-when met (yes/no) | |
| What the engineer said is lost in the gap | |
| Time limit | none set (C11 measures it); the lab took 113 s from the new slot to a green suite; expected 30 minutes for the exercise |
| Time limit met (yes/no) | |

Help requests (one row each):

| What was asked | Doc that should have answered it | Doc change made |
|---|---|---|
| | | |

Errors hit (command, message, what fixed it):

-

## E6. A producer renames a column

| | |
|---|---|
| Start | |
| End | |
| Done-when met (yes/no) | |
| Time limit | none set; expected 20 minutes |
| Time limit met (yes/no) | |

The engineer's written answer, as given:

>

Help requests (one row each):

| What was asked | Doc that should have answered it | Doc change made |
|---|---|---|
| | | |

Errors hit (command, message, what fixed it):

-

## Doc changes made because of this handover

One line each: the file, what changed, and the help request it came from (exercise and row).

-
