#!/bin/sh
# What the ubuntu-24.04 hosted runner lacks: uv, bun, pnpm, elixir, a current PHP, and the headers
# some Python packages compile against. Also picks a work directory on the disk with more room.
set -eu
sudo rm -rf /usr/local/lib/android/sdk/ndk /opt/ghc /usr/local/.ghcup /opt/hostedtoolcache/CodeQL &
sudo add-apt-repository -y ppa:ondrej/php >/dev/null
sudo apt-get update -qq
sudo apt-get install -y -qq --no-install-recommends php8.4-cli php8.4-curl php8.4-mbstring php8.4-xml php8.4-zip \
  php8.4-intl php8.4-sqlite3 php8.4-bcmath php8.4-gd php8.4-mysql php8.4-pgsql >/dev/null
sudo update-alternatives --set php /usr/bin/php8.4
sudo apt-get install -y -qq --no-install-recommends \
  libavif-dev libmariadb-dev libpq-dev libvips-dev portaudio19-dev libsndfile1 ffmpeg libbtrfs-dev libgpgme-dev libudev-dev libkrb5-dev protobuf-compiler \
  libprotobuf-dev libldap2-dev libsasl2-dev libdbus-1-dev libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev \
  libgstreamer-plugins-bad1.0-dev libmagic-dev libxml2-dev libxslt1-dev libxmlsec1-dev >/dev/null
# the distribution's Erlang and Elixir are older than what current projects accept
curl -fsSLo /tmp/otp.tgz https://builds.hex.pm/builds/otp/amd64/ubuntu-24.04/OTP-27.3.4.21.tar.gz
echo "da3b1eb484a6479744893d38409616831f6e99f6755aee392c15c7481d53085a  /tmp/otp.tgz" | sha256sum -c --quiet
sudo mkdir -p /opt/otp && sudo tar xzf /tmp/otp.tgz -C /opt/otp --strip-components=1
sudo /opt/otp/Install -minimal /opt/otp >/dev/null
curl -fsSLo /tmp/elixir.zip https://github.com/elixir-lang/elixir/releases/download/v1.18.4/elixir-otp-27.zip
sudo unzip -q -o /tmp/elixir.zip -d /opt/elixir
{ echo /opt/otp/bin; echo /opt/elixir/bin; } >> "$GITHUB_PATH"
pipx install uv >/dev/null
sudo npm install -g --silent pnpm bun corepack --force
wait
ruby_bin=$(ls -d /opt/hostedtoolcache/Ruby/3.4*/x64/bin 2>/dev/null | tail -1 || true)
[ -n "$ruby_bin" ] && echo "$ruby_bin" >> "$GITHUB_PATH"
[ -n "${JAVA_HOME_21_X64:-}" ] && { echo "JAVA_HOME=$JAVA_HOME_21_X64" >> "$GITHUB_ENV"; echo "$JAVA_HOME_21_X64/bin" >> "$GITHUB_PATH"; }
# Maven Central turns away a machine that asks for as much as this one does; this is Google's copy of it
mkdir -p ~/.m2 && cat > ~/.m2/settings.xml <<'EOF'
<settings><mirrors><mirror><id>central-copy</id><mirrorOf>central</mirrorOf>
<url>https://maven-central.storage-download.googleapis.com/maven2/</url></mirror></mirrors></settings>
EOF
# database servers for the Rails projects, reachable only from this machine
sudo systemctl start postgresql.service mysql.service
sudo -u postgres psql -qc "alter user postgres password 'bench'"
work=/tmp/bench
if [ -d /mnt ] && [ "$(df --output=avail /mnt | tail -1)" -gt "$(df --output=avail / | tail -1)" ]; then
  work=/mnt/bench
fi
sudo mkdir -p "$work" && sudo chown "$(id -u):$(id -g)" "$work"
echo "BENCH_WORK=$work" >> "$GITHUB_ENV"
df -h / /mnt
