{dockerfile}
COPY workloads/visible {scripts}/workloads/visible
WORKDIR {repo}
RUN test "$(git rev-parse HEAD)" = "{commit}"
{link}
# Snapshot untracked files left by the image build without changing the agent's index.
RUN export GIT_INDEX_FILE=/tmp/endlessperf-build.index && git read-tree HEAD \
    && git add -N --all && git -c core.fileMode=false diff --binary --no-renames \
       --no-ext-diff --no-textconv --diff-filter=A HEAD > .git/endlessperf-build.diff \
    && rm "$GIT_INDEX_FILE"
