# Viewer performance checks

The baseline is `c2a697c`. The request counts are per endpoint, measured with
Vitest's virtual clock and immediately resolved fixture responses. The initial
window is `[0, 60s)` and includes the initial request. The tab hides just after
that request settles in the visibility scenario.

| Detail and work, counts per endpoint | Baseline | Optimized |
| --- | ---: | ---: |
| Active incident, default interval, first 60 s | 30 | 30 |
| Completed incident with settled work, first 60 s | 30 | 4 |
| Active incident, hidden for 60 s | 30 | 0 |
| Active incident, immediately on return | 0 | 1 |
| Active incident, first 60 s after return | 29 | 30 |

Automatic polling uses 2 s during active incidents, pending work, or request
errors, and 15 s after the incident and its work settle. The interval selector
allows a fixed override and a return to automatic polling. The hidden-tab count
covers newly scheduled requests. A request already in flight may finish while
hidden. Refresh on return supersedes any remaining request.

Run `npm.cmd ci` and `npm.cmd test -- src/__tests__/incident-detail-polling.test.tsx`
in `frontend/viewer`. For the baseline, copy that one test into the same relative
location in a separate checkout of `c2a697c` and set
`$env:VIEWER_POLLING_BASELINE = '1'` before running it. Clear the variable for
the optimized run. The test also checks an unchanged payload skips diagnosis
recalculation and a work-only change still reaches diagnosis.

Run `npm.cmd run build` from `frontend/viewer` at both revisions with the same
environment. The Next.js 15.5.24 production build table on Windows with Node
24.19.0 and no live API configured reported the following rounded values.

| `/incidents/[incidentId]` | Baseline | Optimized |
| --- | ---: | ---: |
| Route size | 137 kB | 13.7 kB |
| First Load JS | 307 kB | 184 kB |

These are build estimates and fixture request counts. They do not measure
production API latency, transferred response sizes, or browser CPU time.
