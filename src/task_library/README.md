# Author a Veetbot task

Installed packages live in `src/task_library/<domain>/<name>/` in the main Veetbot repository.
Use `code.read` to inspect a sibling package and its fixtures. Use `code.draft` on the
running release to add `__init__.py`, `manifest.json`, `task.py` and `fixtures.py`.
The manifest names the input and output contracts and describes the task for discovery.
Keep the implementation in `task.py`; its bytes and the manifest identify the revision.
Use `code.test` with pytest target `tests/unit/test_task_library.py`. Each installed
package's `fixtures.verify()` runs there. Include an expected success, failure or uncertain
input, and a boundary case for the new behavior. Use generated or public fixtures.
The deployment enables authoring with `AGENT_CODE_TOOLS_ENABLED` and proposals with
`AGENT_CODE_PROPOSALS_ENABLED`.
An owner-authorized `code.propose` submits the exact release-based diff through the usual
review path. Once merged and released, the catalogue discovers the package automatically.

For a general computation, declare `json.v1` for both contracts and implement
`run(value)` returning JSON. Use `python -m task_library list` or pipe a JSON input
to `python -m task_library run domain.name` in the ordinary offline sandbox.
For video, declare `video.gray8.v1` and `video.spans.v1`. The editing Mac supplies
a batch of luma frames, their source and sample rates, and source-relative bounds.
Return contiguous half-open spans covering the entire input, each marked `usable`,
`excluded` or `uncertain`. Use the existing camera-stability and sharpness fixtures
as examples. Each editing job uses its existing folder grant. Native Final Cut controls
and source decoding belong to its adapter. A new input domain with additional permissions
needs an explicit adapter.
