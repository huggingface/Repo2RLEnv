# Repo2RLEnv usage service

Two Docker Spaces share one private [bucket](https://huggingface.co/docs/hub/spaces-storage).
The application never needs a Hub token. An authorized FineEnvs admin needs a Hub login
with permission to manage resource groups, buckets and Spaces during setup.

```text
Controller      ── HTTPS POST ──► Collector ── daily increments ──► Private bucket
                                                                        │
FineEnvs admins ── Hub login ──► Private dashboard ◄── read-only mount ──┘
```

## Deploy safely

1. In FineEnvs, create a [resource group](https://huggingface.co/docs/hub/enterprise-resource-groups)
   for Repo2RLEnv usage. Disable automatic enrollment. Include only organization admins.
   Create the following resources in that group. Start with **both Spaces private**.

   | Resource under FineEnvs | Type | Access |
   | --- | --- | --- |
   | `repo2rlenv-usage-counts` | Private bucket | No public access |
   | `repo2rlenv-usage` | Docker Space on CPU Basic | Mount that bucket read-write at `/data/usage` |
   | `repo2rlenv-usage-dashboard` | Docker Space on CPU Basic | Mount it read-only at `/data/usage` |

2. Stage the two allowlisted builds in a new directory. Review the files and upload
   each directory only to its corresponding **private** Space. The app selects its
   role using the Hub-provided `SPACE_ID`. Other Space IDs refuse to start.

   ```bash
   python packages/usage/stage.py workspace/usage-build
   hf upload FineEnvs/repo2rlenv-usage workspace/usage-build/collector . --repo-type space
   hf upload FineEnvs/repo2rlenv-usage-dashboard workspace/usage-build/dashboard . --repo-type space
   ```

3. As an admin, verify both apps start and the bucket mounts have the expected
   permissions. Check that a signed-out browser and a non-admin cannot access the
   dashboard or the bucket. The dashboard relies on Hub access control. **Never
   give the dashboard protected visibility**, which exposes the running app.
4. When ready to accept public writes, set only the collector to
   [protected](https://huggingface.co/docs/hub/spaces-overview#visibility).
   Verify its unauthenticated `GET /` returns only a health message, `GET /v1/count`
   returns 405 and `GET /dashboard` returns 404. Post one synthetic report from
   [the service tests](../../tests/test_usage_service.py) and check the private
   dashboard after a flush. Recheck all three resources and their access boundaries.
5. Verify the host in [client.py](../../src/repo2rlenv/usage/client.py) matches the
   collector and that the opt-out works before every release. Reporting is on by
   default from 0.9.9. Set `REPO2RLENV_USAGE=0` for local testing and CI. Keep
   [the privacy guide](../../docs/guides/usage-stats.mdx) and the release allowlist
   in [schema.py](../../src/repo2rlenv/usage/schema.py) current. Deploy compatible
   schema changes to both Spaces before shipping a new client. Never embed a key.

## Operations

- Run exactly one replica and one worker on the collector. The store has one writer.
  Request logs are disabled. HTTPS termination, connection metadata and private
  access control are handled by the Hub.
- The collector accepts a fixed vocabulary and bodies up to 512 bytes. Its global
  limit is 600 submission attempts per minute after basic header checks. Anyone
  can submit valid-looking reports. Don't use these counts for billing or quotas.
- Counters flush every 30 seconds and on clean shutdown. Two alternating snapshots
  allow recovery from a partial write. A crash can lose recent updates. Repeated
  storage errors keep counts in memory. A sleeping Space delays expiry and may
  miss short-lived clients. The dashboard reads the latest valid snapshot.
- To pause intake, switch the collector back to private. Keep the hostname reserved
  while released clients reference it. Review group membership after role changes.
  To erase counters, stop the writer before removing both snapshots.
- Run `uv run --all-extras pytest tests/test_usage.py tests/test_usage_service.py`
  from the repository root. Tests use synthetic reports and local temporary files.
