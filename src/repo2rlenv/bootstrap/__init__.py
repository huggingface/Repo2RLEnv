"""Build and cache a repository's bootstrap image.

Use a trusted Dockerfile with Docker or Hugging Face Jobs, or let an LLM
iterate on a build inside a local Docker container. See docs/reference/BOOTSTRAP.md.

----------------------------------------------------------------------------
Acknowledgment
----------------------------------------------------------------------------
The "LLM agent iterates shell commands inside a long-lived container, then
commits to an image" pattern is the same approach used by:

  RepoLaunch (Microsoft / SWE-bench-Live, NeurIPS '25)
  https://github.com/microsoft/RepoLaunch    (MIT)

This module is an INDEPENDENT IMPLEMENTATION of that pattern — no code is
copied from RepoLaunch. We use a standard ReAct-style Thought/Action/Input
agent loop with our own prompts, tool surface, and Docker primitives. The
upstream MIT license does not apply to this file; Repo2RLEnv is Apache-2.0.
----------------------------------------------------------------------------
"""

from repo2rlenv.bootstrap.runner import ensure_bootstrap
from repo2rlenv.bootstrap.spec import BootstrapResult, LanguageHint

__all__ = ["BootstrapResult", "LanguageHint", "ensure_bootstrap"]
