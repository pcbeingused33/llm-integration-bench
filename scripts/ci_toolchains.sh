#!/bin/sh
# What the ubuntu-24.04 hosted runner lacks: uv, bun, pnpm, elixir, and the headers some Python
# packages compile against. Also picks a work directory on the disk with more room.
set -eu
sudo rm -rf /usr/local/lib/android /opt/ghc /usr/local/.ghcup /opt/hostedtoolcache/CodeQL &
sudo apt-get update -qq
sudo apt-get install -y -qq --no-install-recommends elixir erlang-dev erlang-xmerl erlang-eunit erlang-tools \
  libavif-dev libmariadb-dev libpq-dev libvips-dev portaudio19-dev libsndfile1 ffmpeg >/dev/null
pipx install uv >/dev/null
sudo npm install -g --silent pnpm bun corepack --force
wait
ruby_bin=$(ls -d /opt/hostedtoolcache/Ruby/3.4*/x64/bin 2>/dev/null | tail -1 || true)
[ -n "$ruby_bin" ] && echo "$ruby_bin" >> "$GITHUB_PATH"
[ -n "${JAVA_HOME_21_X64:-}" ] && { echo "JAVA_HOME=$JAVA_HOME_21_X64" >> "$GITHUB_ENV"; echo "$JAVA_HOME_21_X64/bin" >> "$GITHUB_PATH"; }
work=/tmp/bench
if [ -d /mnt ] && [ "$(df --output=avail /mnt | tail -1)" -gt "$(df --output=avail / | tail -1)" ]; then
  work=/mnt/bench
fi
sudo mkdir -p "$work" && sudo chown "$(id -u):$(id -g)" "$work"
echo "BENCH_WORK=$work" >> "$GITHUB_ENV"
df -h / /mnt
