# EndlessPerf 1.0 for Harbor

## Overview

Generate the 46 tasks in the [EndlessPerf 1.0 release](https://github.com/cogito233/EndlessPerf-Preview/tree/2ae6429f2c78a23a2211d3e39ff6b4441ecba71f) and evaluate repository patches with the upstream CPB harness on a local Linux Docker host.

## What is EndlessPerf?

[EndlessPerf](https://tychoresearch.github.io/endlessperf/) measures how much faster an agent can make real software while preserving its behavior. The release covers 34 API tasks and 12 end-to-end tasks across 43 repositories and nine languages. A score of 1000 corresponds to the repaired human reference. Scores are uncapped.

## Adapter Features

- Uses the published task IDs in `results/cells46.json` and copies each `problem.md` by default. For paired model runs, import the same rendered instructions as the upstream runner.
- Builds the agent workspace from the upstream Dockerfile and visible files. The adapter filters the context itself and omits the upstream `.dockerignore` so Docker can copy `workloads/visible`. Harbor supplies the solution only to the oracle.
- Selects the six Human-Fixed replacements and the other 40 original reference patches.
- Exports the diff against the original base, including new files and committed changes. The custom Harbor verifier runs CPB on the host in fresh containers. Hidden tests, 139 hidden workloads and the four-seed corpora for 43 tasks stay outside the agent build context.
- Reports correctness and the speed ratio separately. The metric uses the geometric mean of the ratios across all tracks. An incomplete run reports counts only.

## Generated Task Structure

```text
datasets/endlessperf/<task-id>/
  task.toml
  instruction.md
  environment/
    Dockerfile
    build.sh
    test.sh
    workloads/visible/
  solution/
    reference.patch
    solve.sh
  tests/
    test.sh
```

Some tasks also include public build dependencies such as lockfiles or source slices.

## Run Evaluation / Harness

The proposed registry name is `endlessperf/endlessperf@v1.0`. During development, generate local tasks as described below. Run from `src/endlessperf` with the supplied job file so Harbor loads the verifier and metric.

```bash
uv run harbor run -c run_endlessperf.yaml
ENDLESSPERF_EXPECTED_TASKS=1 uv run harbor run -c run_endlessperf.yaml -i '*c-t1-cjson-001'
```

Harbor drops trials without rewards before calling the metric. By default the metric expects one result for each of the 46 tasks. For an intentional subset, set `ENDLESSPERF_EXPECTED_TASKS` to the number of tasks **selected before execution**. Only a complete timed subset gets a `subset_score`. A patch graded zero counts as a completed trial. If every trial fails to return a reward, check Harbor's exception counts.

The job defaults to one oracle trial at a time. Set `verifier.kwargs.timed` to `false` for build, unit tests, hidden tests and Frozen Fuzz only. Timing adds the Human-Fixed arm, hidden workload measurements and the upstream end-to-end tail latency check. The primary metric is `endlessperf`. Mean `reward` gives the fraction passing correctness checks.

### Timing and CPU placement

The job sets `verifier.kwargs.pairs: 8` to match the technical report. This means eight measured rounds per hidden workload, excluding warmup. Set the same count explicitly in the original runner. Use the same physical host, reserve the measured cores and their SMT siblings, and keep builds and other jobs off those cores. On AMD hosts set `slot_base`, `smt_offset` and `build_cpus` to match the local topology.

With a slot configured, the public harness records other processes' CPU use. By default it does not repeat noisy rounds. To use the upstream retry policy, set `CPB_AMD_INTERFERENCE_THR` in the host environment for both runners to a value calibrated on that machine. Record the CPU assignment and policy with the results.

### Check all 46 tasks with a no-op agent

From this package directory, create an untimed job and keep the oracle configuration intact.

```bash
uv run python - <<'PY'
from pathlib import Path
import yaml
job = yaml.safe_load(Path("run_endlessperf.yaml").read_text())
job["agents"] = [{"name": "nop"}]
job["verifier"]["kwargs"]["timed"] = False
Path("nop.yaml").write_text(yaml.safe_dump(job))
PY
uv run harbor run -c nop.yaml
```

Each trial should produce an empty diff, `no_patch` in `verifier/status.txt` and reward 0. Check both byte counts in `verifier/patch_stats.json`. A nonzero raw size can identify files the image build left behind. A missing raw size indicates a damaged Git checkout. Inspect exceptions separately. An empty patch exits before CPB runs.

## Usage: Create Task Directories

```bash
cd src/endlessperf
uv sync --locked
uv run endlessperf --output-dir datasets/endlessperf
uv run endlessperf --output-dir datasets/subset --task-ids c-t1-cjson-001 go-t2-caddy-001
uv run endlessperf --output-dir datasets/subset --limit 1 --overwrite
uv run python -m unittest discover -s tests
```

The first invocation fetches the pinned public Git revision. For offline generation use `--source /path/to/EndlessPerf-Preview`. Set the same path as `verifier.kwargs.source` for offline verification and `ENDLESSPERF_SOURCE` for the tests. The adapter exports the pinned tree, ignoring local edits.

## Comparison with Original Benchmark (Parity)

Model parity is pending for this revision.

| Agent | Model | Metric | Runs | Dataset Size | Original | Harbor |
|---|---|---|---|---|---|---|
| Pending | Pending | EndlessPerf score | 0 | 46 | Pending | Pending |

The following commands reproduce release validation and the Harbor oracle job. They do not invoke a paid model.

```bash
uv run python -m unittest discover -s tests
uv run harbor run -c run_endlessperf.yaml
```

For a single-patch replay, use the same base, candidate diff, repaired reference and CPU allocation for both runs. Run the upstream [corpus engine](https://github.com/cogito233/EndlessPerf-Preview/blob/2ae6429f2c78a23a2211d3e39ff6b4441ecba71f/fuzz/engine/corpus_engine.py) with the same frozen seeds and digests. Compare arm statuses, workload results and the reference ratio with Harbor's verifier output.

For model parity, use independent generations on each side. The pinned public tree supplies the problem statements. If you have the full prompts from the original runner, save each as `<rendered-dir>/<task-id>/instruction.md`, including the original problem text. The adapter copies the files byte for byte and rejects a missing or mismatched prompt.

```bash
uv run endlessperf --output-dir datasets/endlessperf --instructions-dir /path/to/rendered --overwrite
```

The proposed experiment runs all 46 tasks twice per side with the same model snapshot, instructions, host and timing settings. Use a fresh job for each run. The task allows 120 minutes. For Claude Code, replace the oracle entry in a copy of the job file with the following configuration. Supply the API key through the host environment and use your own Anthropic-compatible endpoint.

```yaml
agents:
  - name: claude-code
    model_name: anthropic/DeepSeek-V4.1-Flash
    base_url: https://inference.example.org
    model_api_format: anthropic_messages
    model_api_key_name: ANTHROPIC_API_KEY
    kwargs:
      version: "2.1.296"
      max_turns: 100
    env:
      BASH_DEFAULT_TIMEOUT_MS: "1200000"
      BASH_MAX_TIMEOUT_MS: "1200000"
```

## Notes & Caveats

The standalone `tests/test.sh` exits with an error and writes no reward. Use the job YAML to load the host verifier. Harbor can install the agent during setup. During execution, `[agent].network_mode = "no-network"` lets Harbor restrict traffic to the inference endpoint. The Linux Docker host needs Harbor's egress-control support and its sidecar image. The verifier launches sibling containers on that host. No Docker socket is mounted into the agent.

The scorer uses a same-session reference on successful trials. Standard failures use the same-session reference when available. Missing patches, Frozen Fuzz failures and failures without a measured reference use the published Human-Fixed task anchor. Infrastructure errors remain missing. The three tasks without a frozen corpus are libvips, Okio and Ktor 001.

## Installation / Prerequisites

Linux, Python 3.12, uv, Git, Bash, unzip, Docker Engine and Docker Compose. The project locks Harbor 0.31.0. Image builds need access to upstream package and repository hosts. CPB uses host CPU affinity and Docker on the same machine.

## Troubleshooting

For a build failure, inspect the trial log and verify that Docker can pull the base and network sidecar images. Regenerate previously exported tasks after updating the adapter. The image records untracked files after setup. The verifier omits unchanged entries from that snapshot and the empty zlib root `.cpb_configured` marker. Edits to generated files stay in the patch.

For a verifier error, inspect `verifier/engine.log` and `verifier/cpb.json`. The adapter preserves CRLF in exported patch hunks. The pinned [upstream engine](https://github.com/cogito233/EndlessPerf-Preview/blob/2ae6429f2c78a23a2211d3e39ff6b4441ecba71f/fuzz/engine/corpus_engine.py#L1432) reads patches in text mode, which can normalize line endings and cause `git apply` failures on CRLF files such as those in PdfPig.

## Citation

EndlessPerf Team. [EndlessPerf technical report](https://tychoresearch.github.io/endlessperf/assets/endlessperf-tech-report.pdf), 2026.

```bibtex
@misc{endlessperf2026,
  title = {EndlessPerf: Evaluating Repository-Level Code Optimization Beyond Historical Human PRs},
  author = {{EndlessPerf Team}},
  year = {2026},
  url = {https://tychoresearch.github.io/endlessperf/}
}
```

## Authors & Contributions

The EndlessPerf team developed the benchmark, reference patches and evaluation harness. [Zixuan Ma](https://github.com/zixuanma-tech) contributed the Harbor adapter.
