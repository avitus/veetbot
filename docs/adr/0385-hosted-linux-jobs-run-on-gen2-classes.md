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

No hosted run has used these classes yet. Until one does, it is unverified
that the organization's plan accepts each class and how long each job takes.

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
  beyond that. At no speedup, the estimates in ADR-0322 and ADR-0323 rise by a
  fifth: about 135 more credits a verify run across `static`, `integration`
  and `browser`.
- The two x86 Linux VM jobs break even only if they run 44% faster, beyond
  CircleCI's own claim, so `sandbox` and `browser-image-x86_64` are expected to
  cost more a run. `browser-image` runs only when its inputs change.
- The macOS jobs, most of the hosted spend, are unaffected.
- The first hosted run after this change is the measurement. If a class is
  refused or a job is slower for its credits, that job returns to its first
  generation class by a one-line edit and a matching change to the gate.
- The exact-tree records are keyed by tree and job, not by class, so jobs
  whose tree already passed still skip.
