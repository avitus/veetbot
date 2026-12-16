# ADR-0385: Hosted Linux jobs run on CircleCI gen 2 resource classes

- Status: Proposed (requested by the repository owner, 2026-12-15)
- Date: 2026-12-15
- Related: ADR-0152, ADR-0230, ADR-0257, ADR-0322, ADR-0323
- Amends: the resource class names in ADR-0322 and ADR-0323. Their sizes,
  node counts and worker counts stand.
- Detailed design: `docs/plan/development-toolchain.md`

## Context

CircleCI offers a second generation of its Linux resource classes, named by
adding `.gen2` to the first-generation name. Its documentation lists them for
the Docker executor and the Linux VM (`machine`) executor, on x86 and on Arm,
with the same CPU counts as the classes they replace. It lists none for macOS.

On 2026-12-15 the owner asked that hosted CI switch to gen 2.

## Decision

1. Every hosted job on a Docker or Linux VM executor requests the gen 2 class
   of the size it already had:

   | Jobs | Before | After |
   | --- | --- | --- |
   | `public-site`, `contract`, `integration`, `apple-ios`, `live`, `package-release`, `deploy-app`, `deploy-nginx` | `small` | `small.gen2` |
   | `static` | `medium` | `medium.gen2` |
   | `browser` | `large` | `large.gen2` |
   | `sandbox`, `browser-image-x86_64` (Linux VM) | `medium` | `medium.gen2` |
   | `browser-image-arm64` (Linux VM, Arm) | `arm.medium` | `arm.medium.gen2` |

2. The four macOS jobs stay on `m4pro.medium`.
3. Nothing else changes: the same images, node counts, worker counts, checks
   and skip and record steps (ADR-0114, ADR-0257). A size change remains a
   separate decision that needs its own measurement, as in ADR-0322 and
   ADR-0323.
4. A gate requires a `.gen2` class on every Linux job, so a new job cannot
   quietly start on the first generation.

## Evidence

One hosted run has used these classes: pipeline 2674 on 2026-12-15, on this
change's own branch. CircleCI accepted every class and every job passed. It is
compared with pipeline 2632 of 2026-12-10, the last requested run on the first
generation, whose tree is 34 commits older. Node minutes are summed over a
job's nodes; credits are estimated from them at the list rates below.

| Job | Gen 1 node minutes | Gen 2 node minutes | Gen 1 credits (est.) | Gen 2 credits (est.) |
| --- | --- | --- | --- | --- |
| `static` | 42.9 | 24.9 | about 429 | about 299 |
| `integration` | 40.8 | 47.3 | about 204 | about 284 |
| `browser` | 8.5 | 6.7 | about 170 | about 161 |
| `contract` | 4.9 | 3.0 | about 25 | about 18 |
| `public-site` | 4.0 | 4.0 | about 20 | about 24 |
| `sandbox` | 5.5 | 5.1 | about 55 | about 92 |
| Total | | | about 903 | about 878 |

- **Same tests, both runs.** The 1,287 integration tests in both runs took
  2,085 seconds on gen 1 and 2,546 on gen 2, 22% longer. The 2,344 shared
  contract tests took 39% less time and the 603 shared browser cases 19% less.
- **Job length.** `static` fell from 11.0 to 7.3 minutes and `browser` from 8.5
  to 6.7. `integration` rose from 11.8 to 15.3 minutes.
- **Start wait.** Every gen 2 Linux job waited 171 to 209 seconds before it
  started. The same jobs waited 1 to 30 seconds in four first-generation runs
  between 2026-12-08 and 2026-12-10. The macOS jobs started within ten seconds
  in pipeline 2674.
- **`browser-image`.** Its inputs had not changed in pipeline 2632, so it has no
  first-generation time to compare. On gen 2 the x86 instance took 5.1 minutes
  (about 92 credits) and the Arm instance 4.1 (about 25).

A control followed the same day: pipeline 2678, the requested run of the
`dev` head that this change is based on, on first-generation classes. The two
trees differ only by this change.

| Job | Gen 1 node minutes (2678) | Gen 2 node minutes (2674) | Same tests, gen 2 against gen 1 |
| --- | --- | --- | --- |
| `static` | 40.4 | 24.9 | not compared |
| `integration` | 36.6 | 47.3 | 1,288 tests, 37% longer |
| `browser` | 9.4 | 6.7 | 639 cases, 19% less |
| `contract` | 5.1 | 3.0 | 2,346 tests, 39% less |
| `public-site` | 4.3 | 4.0 | not compared |
| `sandbox` | 5.9 | 5.1 | not compared |

At the list rates that is about 881 credits on gen 1 and 878 on gen 2. The
first-generation Linux jobs started within two seconds. So the slower
`integration` job is gen 2, not the newer commits.

This is one gen 2 run. It does not separate gen 2 from run-to-run variation,
and it does not show whether the start wait recurs.

CircleCI's price list (updated 2026-10-08) gives these credits a minute:

| Executor and size | Gen 1 | Gen 2 |
| --- | --- | --- |
| Docker x86, 1 CPU | 5 | 6 |
| Docker x86, 2 CPUs | 10 | 12 |
| Docker x86, 4 CPUs | 20 | 24 |
| Linux VM x86, 2 CPUs | 10 | 18 |
| Linux VM Arm, 2 CPUs | 10 | 6 |

Its documentation claims gen 2 is up to 71% faster on Docker x86, up to 24%
faster on the x86 Linux VM and up to 73% faster on the Arm Linux VM, and says
results depend on the workload. The price list marks the Arm gen 2 classes as
beta. The Arm gen 2 VM supports the `ubuntu-2404:current` image the
`browser-image` job uses.

## Consequences

- A Docker job costs the same credits once it runs one sixth faster, and less
  beyond that. `static`, `browser` and `contract` cleared that in the measured
  run; `integration` ran slower and `public-site` no faster, so both cost more.
- The two x86 Linux VM jobs break even only if they run 44% faster, beyond
  CircleCI's own claim. `sandbox` ran 7% faster and cost about two thirds more.
  `browser-image` runs only when its inputs change.
- Across the Linux jobs the measured run cost about the same credits as the
  first generation. With the macOS jobs skipped, the verify workflow would be
  longer, not shorter: `integration` sets its length, and the start wait adds
  about three minutes.
- The macOS jobs, most of the hosted spend, are unaffected.
- Returning `integration`, `sandbox`, `browser-image-x86_64` and `public-site`
  to their first-generation classes would keep the three jobs that gained. That
  is a one-line edit a job and a matching change to the gate.
- On 2026-12-15 the owner chose to keep every Linux job on gen 2 and to watch
  a few more runs first, because the first run on a class may be a cold start.
  Jobs skip a tree that already passed (ADR-0114), so only a requested run on a
  new tree adds a sample. The decision above stands until those runs are read.
- The exact-tree records are keyed by tree and job, not by class, so jobs
  whose tree already passed still skip.
