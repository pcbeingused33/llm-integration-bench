#!/bin/sh
# What the ubuntu-24.04 hosted runner lacks: uv, bun, pnpm, elixir, a current PHP, and the headers
# some Python packages compile against. Also picks a work directory on the disk with more room.
set -eu
sudo rm -rf /usr/local/lib/android /opt/ghc /usr/local/.ghcup /opt/hostedtoolcache/CodeQL &
sudo add-apt-repository -y ppa:ondrej/php >/dev/null
sudo apt-get update -qq
sudo apt-get install -y -qq --no-install-recommends php8.4-cli php8.4-curl php8.4-mbstring php8.4-xml php8.4-zip \
  php8.4-intl php8.4-sqlite3 php8.4-bcmath php8.4-gd >/dev/null
sudo update-alternatives --set php /usr/bin/php8.4
sudo apt-get install -y -qq --no-install-recommends erlang-nox erlang-dev \
  libavif-dev libmariadb-dev libpq-dev libvips-dev portaudio19-dev libsndfile1 ffmpeg >/dev/null
# the distribution's Elixir (1.14) is older than what current projects accept
curl -fsSLo /tmp/elixir.zip https://github.com/elixir-lang/elixir/releases/download/v1.18.4/elixir-otp-25.zip
sudo unzip -q -o /tmp/elixir.zip -d /opt/elixir && echo /opt/elixir/bin >> "$GITHUB_PATH"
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
