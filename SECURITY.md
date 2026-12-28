# Report a security issue

[Report a vulnerability privately on GitHub](https://github.com/huggingface/Repo2RLEnv/security/advisories/new)
or email [adithyaskolavi@huggingface.co](mailto:adithyaskolavi@huggingface.co).
Please keep the details private until a fix is available.

Include the package version or commit, the affected command and provider, and
a minimal example with sensitive data removed. For a published task, include
its dataset revision and task ID. Never send tokens, private code, raw agent
traces or a full environment dump.

## Running and sharing tasks

- Treat source repositories, agents, Dockerfiles, solutions and verifiers as
  untrusted code. Inspect them first and run them in an isolated environment
  without host credentials, privileged mounts or access to a host Docker socket.
- Prefer offline tasks and a separate verifier. Keep model credentials on the
  controller. Only give credentials to a trusted service that needs them.
- Pin the dataset revision. Checksums cover the listed files only. Before using
  a dataset for training, rerun the reference solution and no-op controls and
  check the [known limits of older exports](docs/pipelines/releases.md#using-older-datasets).
- Review task assets, logs and image contents before publishing. If a credential
  has been exposed, revoke it at the provider and review its use.

See the [contribution guide](CONTRIBUTING.md) for routine bugs and dependency updates.
