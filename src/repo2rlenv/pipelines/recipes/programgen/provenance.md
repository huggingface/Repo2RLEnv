# ProgramGen provenance

- Paper: [ProgramGen: Scalable Environment Construction for Long-Horizon Coding Agents](https://arxiv.org/abs/2612.03336).
- Authors: Conghao Xiong and collaborators; see the paper for the full author list.
- Code: [LegoX/ProgramGen](https://github.com/LegoX/ProgramGen).
- Reviewed revision: `4b766f9110b5439a882946492c8f2d72f7bb0451`.
- Code license: Apache-2.0, copyright 2026 ProgramGen contributors.
- The complete upstream license is retained in `UPSTREAM_LICENSE`.

`engine/` is an in-tree port of the pinned upstream generator, including its
forward/reverse stages, prompts, isolation, artifact writers and certification
checks. `presets/` retains the two upstream production configurations.
`images/Dockerfile` retains the upstream native toolchain recipe.
`upstream_sources.json` records original source paths and SHA-256 hashes for the
ported files and contract tests. No upstream package is installed at runtime.

Repo2RLEnv adaptations:

- Imports and package-resource lookups use the owned namespace. Upstream CLI
  entry points are excluded; the public integration uses Repo2RLEnv's CLI.
- Formatting and equivalent lint fixes follow repository conventions. Public
  reexports and deferred imports are retained where they affect contracts.
- POSIX-only imports are guarded for Windows package discovery. Text subprocesses
  decode UTF-8 explicitly; byte-sensitive probes retain binary output.
- Every direct model request requires a bound `BudgetLedger`. Reservations precede
  dispatch; incomplete responses retain their allowance and stop further calls.
  The bounded upstream author loop uses this transport through a provider plugin.
- The public controller uses shared remote jobs, recovery receipts and the Rich
  recipe UI. It labels exports before certification, keeping construction checks
  distinct from evidence-backed quality acceptance.
- New Python forward exports use an owned private verifier. Only bounded regular
  source files cross into a fresh container; trusted configuration and tests are
  restored there. The shared UID/process-isolation launcher runs setup and tests
  in a disposable venv before a trusted process computes the upstream reward.
  This changes the runtime contract, not the measured suite or denominator.
  Non-Python forward exports retain the upstream shared runtime and are labeled
  `needs_repair`. Original campaign exports and certificates remain unchanged.
- An optional private Hub bucket relays large evidence archives. Transfer receipts
  bind SHA-256 and size; extraction limits and original certificate checks remain
  mandatory. Upload credentials are scoped to a separate controller process.
- Reverse Harbor exports inline the retained toolchain Dockerfile and build their
  sidecars through Compose. This removes the generating worker's local image as
  an external dependency. The final consumer checks rebuild these artifacts and
  tag the images with the exact content-derived names shipped in Compose.
- Reverse reference builds install explicit APT dependencies without recommended
  packages, avoiding unrelated desktop dependencies. Workers reuse the author
  image by immutable local image ID; failed pulls retain diagnostic output.
- Reverse documentation instructions require reading the pinned usage files and
  separate document/asset directories. Quality reports distinguish documentation
  failures from test-generation failures; the original acceptance gates remain.
- Documentation-only rejection uses the bounded repair coordinator, retaining the
  validated executable and tests. Each repair writes separate docs and traces;
  failed build/test checks never become a documentation-only retry.
- Reverse test prompts receive the actual configured category minimum on default,
  custom-template and context-retry paths. The production preset still requires
  eight surviving behavior categories; generic upstream examples are retained.
- Forward specifications retain authored behavioral prose when they exceed the
  document cap, with the existing `hard` pool label. The upstream 90/55-word
  capability truncation is removed after a blind trial exposed missing semantics.
- The portable reverse oracle explicitly starts its supervisor as root despite
  the public image's `USER agent`; its reference worker still drops privileges.
  Failed readiness retains container logs and state before cleanup.
- Model receipts retain complete JSON request bodies in private, hash-bound
  evidence without authentication headers. Older campaign wheels retained only
  request digests and tool traces; that evidence is not retroactively recreated.
- The worker request pins the repository SHA, keeps credentials outside task
  files, selects Harbor output and enforces the upstream production quality floor.
- Closed-book cleanup preserves license and notice documents, including Markdown
  and reStructuredText variants required by package metadata. Ordinary source
  documentation and the reference implementation remain excluded.
- Native Messages requests support explicit effort and automatic prompt caching.
  Complete malformed responses retain measured cost before bounded recovery;
  partial responses remain uncertain. Native admission-limit rejections with
  Retry-After use the existing bounded backoff.
- Capability probes use Repo2RLEnv's remote-worker interface and test actual
  Landlock file denial. They report forward/reverse readiness separately.
- Author tools can explicitly select a pinned Docker runtime when the cloud kernel
  cannot mount a private proc filesystem in nested bubblewrap. This is an owned
  runtime adaptation, not upstream behavior or an automatic fallback. It retains
  private PID/network namespaces, drops capabilities, mounts the runtime read-only
  and exposes only selected task paths. The Docker client receives no candidate
  environment overrides; cleanup removes the owned tool container on timeout.
  Startup probes exercise real Read/Write/Bash tools before any paid request.

The parity tests use synthetic fixtures and block live model/cloud calls.
Passing them does not establish end-to-end generation or reproduction results.
Provider/model selection and candidate selection differ from the paper and must
be included in campaign results; no training-score equivalence is claimed.

This is an experimental environment-generation reproduction; construction and
independent quality findings are documented separately. Model training and
the paper's benchmark scores are outside its scope. Candidate repositories and
generated task artifacts retain their own license and provenance records;
Apache-2.0 on the generator does not relicense them.
